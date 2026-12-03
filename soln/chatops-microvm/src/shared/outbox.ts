import { randomUUID } from 'node:crypto';
import { SendMessageCommand, SQSClient } from '@aws-sdk/client-sqs';
import { groupIdFor, type OutboundMessage } from './job';

const sqs = new SQSClient({});

/**
 * The only way the router and the agent speak to a user: hand a message to the
 * response queue and let the intake function deliver it.
 *
 * Producers therefore need `sqs:SendMessage` on one queue instead of a channel
 * access token, which is the point — see `OutboundMessage`.
 */
export const send = async (
  message: Omit<OutboundMessage, 'kind' | 'createdAt'>,
): Promise<void> => {
  const queueUrl = process.env.RESPONSE_QUEUE_URL;
  if (queueUrl === undefined) throw new Error('RESPONSE_QUEUE_URL is not set');

  const body: OutboundMessage = { ...message, kind: 'outbound', createdAt: Date.now() };

  await sqs.send(
    new SendMessageCommand({
      QueueUrl: queueUrl,
      MessageBody: JSON.stringify(body),
      // Same conversation grouping as the inbound queues, so a conversation's
      // messages are delivered in the order they were produced.
      MessageGroupId: groupIdFor(message.channelId, message.conversationId),
      // A random dedup id, deliberately: two identical messages to the same
      // conversation (a repeated "working on it") are legitimate, and content-based
      // dedup would silently swallow the second one.
      MessageDeduplicationId: randomUUID(),
    }),
  );
};
