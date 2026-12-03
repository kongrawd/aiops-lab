import { SqsFifoPartialProcessorAsync, processPartialResponse } from '@aws-lambda-powertools/batch';
import { Logger } from '@aws-lambda-powertools/logger';
import { SendMessageCommand, SQSClient } from '@aws-sdk/client-sqs';
import type { SQSHandler, SQSRecord } from 'aws-lambda';
import { resolveBotConfig } from '../shared/botConfig';
import { decide, normalizeEvent, toPrompt, type NormalizedEvent, type RejectReason, type WebhookMapping } from '../shared/mapping';
import { groupIdFor, type AgentJob, type IntakeMessage } from '../shared/job';
import * as outbox from '../shared/outbox';
import { withinQuota } from '../shared/quota';

/**
 * Stage 2 — the filter.
 *
 * This function exists so an agent microVM never boots for nothing. Dropping an
 * `unfollow`, a delivery receipt, a sticker, off-prefix chatter or an
 * unauthorised user costs a few milliseconds of a 512 MB Lambda here, versus a
 * container cold start plus a model call if the agent had to decide.
 *
 * It makes exactly four decisions, cheapest first:
 *   1. shape      — does the mapping recognise this as an actionable event?
 *   2. authority  — is this user allowed to drive the agent?
 *   3. budget     — is the conversation within its hourly quota?
 *   4. handoff    — enqueue the agent job, then acknowledge the human.
 *
 * It never talks to the chat platform directly: every user-visible message goes
 * onto the response queue for the intake function to deliver, so this function
 * holds no channel access token.
 */

const logger = new Logger({ serviceName: 'chatops-router' });
const sqs = new SQSClient({});

/**
 * `SqsFifoPartialProcessorAsync` is where a library earns its place: on failure it
 * fails the rest of *that message group* — so a conversation is never processed out
 * of order — while letting other conversations in the same batch complete.
 * Hand-rolling that ordering rule is exactly the kind of thing that looks right and
 * is not.
 */
const processor = new SqsFifoPartialProcessorAsync();

/** Reject reasons the user should hear about. The rest are silent by design. */
const userVisible = (mapping: WebhookMapping, reason: RejectReason): string | undefined =>
  reason.kind === 'message-type' ? mapping.unsupportedReply : undefined;

/** Queue a message for the intake function to deliver. */
const say = (
  event: NormalizedEvent,
  channelAccessTokenArn: string,
  message: { readonly intent: 'typing' | 'text'; readonly text?: string },
): Promise<void> =>
  outbox.send({
    channelId: event.channelId,
    mappingId: event.mappingId,
    conversationId: event.conversationId,
    channelAccessTokenArn,
    intent: message.intent,
    ...(message.text === undefined ? {} : { text: message.text }),
    // Pass the reply token along; the intake function decides whether it is still
    // fresh enough to use and falls back to a push if not.
    ...(event.replyToken === undefined ? {} : { replyToken: event.replyToken }),
    ...(event.userId === undefined ? {} : { userId: event.userId }),
  });

const handleRecord = async (record: SQSRecord): Promise<void> => {
  const intake = JSON.parse(record.body) as IntakeMessage;

  const config = await resolveBotConfig(intake.channelId);
  if (!config.ok) {
    // Config vanished between ingest and here. Drop rather than retry: retrying a
    // missing config just burns the receive count on the way to the DLQ.
    logger.warn('dropping event, config unresolved', {
      channelId: intake.channelId,
      reason: config.error,
    });
    return;
  }
  const { mapping, profile, systemPrompt, allowedUserIds, hourlyQuota, channelAccessTokenArn } =
    config.value;

  // 1. Shape.
  const normalized = normalizeEvent(mapping, intake.channelId, intake.rawEvent, intake.eventId);
  if (!normalized.ok) {
    logger.warn('unnormalisable event', { channelId: intake.channelId, reason: normalized.error });
    return;
  }
  const event = normalized.value;

  const verdict = decide(mapping, event);
  if (!verdict.ok) {
    logger.info('filtered', { reason: verdict.error, conversationId: event.conversationId });
    const text = userVisible(mapping, verdict.error);
    if (text !== undefined) await say(event, channelAccessTokenArn, { intent: 'text', text });
    return;
  }

  // 2. Authority. An absent allowlist means open access — deliberate, so a lab
  // deployment works out of the box, and called out in the README as the first
  // thing to set before this faces a real channel.
  if (allowedUserIds !== undefined && (event.userId === undefined || !allowedUserIds.includes(event.userId))) {
    logger.warn('denied', { userId: event.userId, conversationId: event.conversationId });
    await say(event, channelAccessTokenArn, {
      intent: 'text',
      text: 'You are not authorised to use this ChatOps agent.',
    });
    return;
  }

  // 3. Budget. An agent run costs real money and can call AWS APIs, so the
  // conversation quota is enforced before the job exists — not inside the agent,
  // where a runaway loop would already have done the spending.
  const quota = await withinQuota(event.conversationId, hourlyQuota);
  if (!quota.ok) {
    logger.warn('quota exceeded', { conversationId: event.conversationId, reason: quota.error });
    await say(event, channelAccessTokenArn, {
      intent: 'text',
      text: `Rate limit reached (${hourlyQuota} requests/hour for this conversation). Try again later.`,
    });
    return;
  }

  // 4. Handoff.
  const job: AgentJob = {
    kind: 'agent-job',
    channelId: intake.channelId,
    conversationId: event.conversationId,
    event,
    prompt: toPrompt(mapping, event),
    profile,
    systemPrompt,
    channelAccessTokenArn,
    enqueuedAt: Date.now(),
  };

  await sqs.send(
    new SendMessageCommand({
      QueueUrl: process.env.AGENT_QUEUE_URL,
      MessageBody: JSON.stringify(job),
      // Same grouping as intake, so ordering holds end to end.
      MessageGroupId: groupIdFor(intake.channelId, event.conversationId),
      MessageDeduplicationId: event.eventId,
    }),
  );

  // Acknowledge only after the enqueue succeeds: a typing indicator with no job
  // behind it is worse than a moment of silence.
  await say(event, channelAccessTokenArn, { intent: 'typing' });

  logger.info('dispatched', { conversationId: event.conversationId, profile });
};

export const handler: SQSHandler = async (event, context) =>
  processPartialResponse(event, handleRecord, processor, { context });
