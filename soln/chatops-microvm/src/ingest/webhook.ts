import { createHash, timingSafeEqual } from 'node:crypto';
import { Logger } from '@aws-lambda-powertools/logger';
import { SendMessageBatchCommand, SQSClient } from '@aws-sdk/client-sqs';
import type { APIGatewayProxyEventV2, APIGatewayProxyResultV2 } from 'aws-lambda';
import { BUILTIN_MAPPINGS, DEFAULT_MAPPING_ID, readSecret, resolveBotConfig } from '../shared/botConfig';
import { channelIdOf, conversationIdOf, eventIdOf, extractEvents } from '../shared/mapping';
import { groupIdFor, type IntakeMessage } from '../shared/job';
import { verifySignature } from '../shared/signature';

/**
 * Inbound half of the intake function — authenticate and enqueue, nothing else.
 *
 * This is the only code bound by LINE's rule that a webhook must be answered with
 * HTTP 200 within 2 seconds, so it does the minimum that cannot be deferred —
 * verify the HMAC, which needs the live request — and hands the raw event to the
 * router for everything that can be.
 *
 * The outbound half lives in `outbound.ts`. Both directions of the channel sit in
 * one function on purpose; see `OutboundMessage` for why.
 */

const logger = new Logger({ serviceName: 'chatops-intake' });
const sqs = new SQSClient({});

const json = (statusCode: number, body: unknown): APIGatewayProxyResultV2 => ({
  statusCode,
  headers: { 'content-type': 'application/json' },
  body: JSON.stringify(body),
});

/** Raw bytes exactly as sent — re-serialising would invalidate the HMAC. */
const rawBodyOf = (event: APIGatewayProxyEventV2): string =>
  event.isBase64Encoded && event.body !== undefined
    ? Buffer.from(event.body, 'base64').toString('utf8')
    : (event.body ?? '');

const constantTimeEquals = (a: string, b: string): boolean => {
  const [ab, bb] = [Buffer.from(a), Buffer.from(b)];
  return ab.length === bb.length && timingSafeEqual(ab, bb);
};

/**
 * Optional CloudFront shared secret. Defence-in-depth so the HTTP API is not
 * usefully callable directly; the HMAC below is the real authenticator.
 */
const originAllowed = (headers: Readonly<Record<string, string | undefined>>): boolean => {
  const expected = process.env.ORIGIN_VERIFY_VALUE;
  return expected === undefined || constantTimeEquals(headers['x-origin-verify'] ?? '', expected);
};

const parseJson = (body: string): unknown => {
  try {
    return body.length > 0 ? JSON.parse(body) : {};
  } catch {
    return undefined;
  }
};

export const handleWebhook = async (event: APIGatewayProxyEventV2): Promise<APIGatewayProxyResultV2> => {
  // API Gateway payload format 2.0 lowercases header names; mappings assume that.
  const headers = event.headers as Readonly<Record<string, string | undefined>>;
  if (!originAllowed(headers)) return json(403, { error: 'forbidden' });

  const rawBody = rawBodyOf(event);
  const body = parseJson(rawBody);
  if (body === undefined) return json(400, { error: 'malformed json' });

  // The mapping must be known *before* verification because it names the
  // signature header, and the channel id comes from a not-yet-verified body.
  // That ordering is unavoidable and safe: picking a different channel id only
  // changes which secret the forgery is checked against, and an attacker still
  // cannot produce a valid HMAC for it.
  const bootstrap = BUILTIN_MAPPINGS[process.env.DEFAULT_MAPPING_ID ?? DEFAULT_MAPPING_ID]!;
  const channelId = channelIdOf(bootstrap, body) ?? 'default';

  const config = await resolveBotConfig(channelId);
  if (!config.ok) {
    // 200, not 4xx: LINE retries non-2xx and eventually disables the webhook.
    // One misconfigured channel must not take the shared endpoint down.
    logger.warn('config unresolved', { channelId, reason: config.error });
    return json(200, { ignored: true });
  }

  const { mapping, channelSecretArn } = config.value;
  const verified = verifySignature(mapping, rawBody, headers, await readSecret(channelSecretArn));
  if (!verified.ok) {
    // Genuinely unauthenticated: a real platform request always carries a valid
    // signature, so 403 here is correct and will not trip LINE's retry logic.
    logger.warn('signature rejected', { channelId, reason: verified.error });
    return json(403, { error: 'invalid signature' });
  }

  const rawEvents = extractEvents(mapping, body);
  // LINE's "Verify" button posts an empty events array. Ack and stop.
  if (rawEvents.length === 0) return json(200, { ok: true, verification: true });

  const receivedAt = Date.now();
  const entries = rawEvents.map((rawEvent, index) => {
    const eventId = eventIdOf(
      mapping,
      rawEvent,
      // No platform event id: hash the content so a redelivery still lands on the
      // same dedup id. The index disambiguates identical events in one batch.
      createHash('sha256').update(`${index}:${JSON.stringify(rawEvent)}`).digest('hex'),
    );
    const message: IntakeMessage = {
      kind: 'intake',
      channelId,
      mappingId: mapping.id,
      rawEvent,
      eventId,
      receivedAt,
    };
    return {
      Id: String(index),
      MessageBody: JSON.stringify(message),
      // One group per conversation, so a conversation's turns stay ordered all
      // the way through the router to the agent.
      MessageGroupId: groupIdFor(channelId, conversationIdOf(mapping, rawEvent) ?? channelId),
      MessageDeduplicationId: eventId,
    };
  });

  const result = await sqs.send(
    new SendMessageBatchCommand({ QueueUrl: process.env.INTAKE_QUEUE_URL, Entries: entries }),
  );

  // Partial batch failures are logged but still acked: LINE would redeliver the
  // *whole* webhook, and SQS dedup would then drop the events that did succeed.
  if (result.Failed !== undefined && result.Failed.length > 0) {
    logger.error('intake enqueue partial failure', { channelId, failed: result.Failed });
  }

  return json(200, { ok: true, accepted: entries.length - (result.Failed?.length ?? 0) });
};
