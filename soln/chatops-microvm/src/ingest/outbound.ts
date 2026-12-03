import { SqsFifoPartialProcessorAsync, processPartialResponse } from '@aws-lambda-powertools/batch';
import { Logger } from '@aws-lambda-powertools/logger';
import type { Context, SQSEvent, SQSRecord } from 'aws-lambda';
import { readSecret } from '../shared/botConfig';
import * as line from '../shared/channel/line';
import type { OutboundMessage } from '../shared/job';

/**
 * Outbound half of the intake function — the only code that sends a message to a
 * chat platform.
 *
 * Consolidating delivery here is what keeps the channel access token out of the
 * router and, more importantly, out of the agent: the component running
 * LLM-authored `bash` cannot speak as the bot even if it is fully compromised.
 */

const logger = new Logger({ serviceName: 'chatops-intake' });
const processor = new SqsFifoPartialProcessorAsync();

/**
 * LINE reply tokens are single-use and expire about a minute after the webhook.
 * 45 seconds leaves margin for queue latency while still preferring the reply
 * path, which is free and threads to the original message.
 */
const REPLY_TOKEN_TTL_MS = 45_000;

/** Channel clients, keyed by mapping id. Adding a platform means adding one entry. */
const clients = {
  line: { reply: line.reply, push: line.push, showTyping: line.showTyping },
} as const;

const clientFor = (mappingId: string) => clients[mappingId as keyof typeof clients] ?? clients.line;

const deliver = async (record: SQSRecord): Promise<void> => {
  const message = JSON.parse(record.body) as OutboundMessage;
  const client = clientFor(message.mappingId);
  const accessToken = await readSecret(message.channelAccessTokenArn);

  if (message.intent === 'typing') {
    // Only meaningful in 1:1 chats, and the client already swallows the rejection
    // LINE returns for groups, so a missing userId is simply a no-op.
    if (message.userId !== undefined) await client.showTyping(accessToken, message.userId);
    return;
  }

  const text = message.text ?? '';
  if (text.length === 0) return;

  const replyable =
    message.replyToken !== undefined && Date.now() - message.createdAt < REPLY_TOKEN_TTL_MS;

  if (replyable) {
    try {
      await client.reply(accessToken, message.replyToken!, text);
      return;
    } catch (e) {
      // A spent or expired token is expected often enough that it is not an error;
      // fall through to push rather than fail the record and retry the whole thing.
      logger.info('reply failed, falling back to push', { reason: String(e) });
    }
  }

  // Throwing here is deliberate: it marks the record failed so SQS redelivers, and
  // a persistently undeliverable answer lands in the DLQ where the alarm sees it.
  await client.push(accessToken, message.conversationId, text);
};

export const handleOutbound = async (event: SQSEvent, context: Context) =>
  processPartialResponse(event, deliver, processor, { context });
