import * as cdk from 'aws-cdk-lib/core';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { Construct } from 'constructs';

export interface FifoJobQueueProps {
  /**
   * Timeout of the consumer Lambda. Visibility timeout is *derived* from it
   * rather than configured separately: if visibility were shorter than the
   * consumer's timeout, SQS would hand the same message to a second consumer
   * while the first is still working — for an LLM agent that means paying
   * twice and replying twice.
   */
  readonly consumerTimeout: cdk.Duration;
  readonly maxReceiveCount?: number;
  readonly retentionPeriod?: cdk.Duration;
}

/** Immutable handle to a queue + its dead-letter queue. */
export interface FifoJobQueue {
  readonly queue: sqs.IQueue;
  readonly deadLetterQueue: sqs.IQueue;
}

/**
 * Factory (not a `Construct` subclass) so the stack composes plain values.
 * The only thing a subclass would buy us is `this`, and we never need it —
 * every caller wants the returned record, not an object with behaviour.
 *
 * FIFO rather than standard, for two reasons that both matter in chat:
 *  - `MessageGroupId` = one LINE conversation ⇒ a user's messages are processed
 *    strictly in order and never concurrently with each other. A standard queue
 *    would let turn 2 overtake turn 1 and corrupt conversation state.
 *  - `MessageDeduplicationId` = LINE's `webhookEventId` ⇒ LINE's at-least-once
 *    webhook redelivery is absorbed for free inside the 5-minute dedup window.
 */
export const createFifoJobQueue = (
  scope: Construct,
  id: string,
  props: FifoJobQueueProps,
): FifoJobQueue => {
  const deadLetterQueue = new sqs.Queue(scope, `${id}Dlq`, {
    fifo: true,
    encryption: sqs.QueueEncryption.SQS_MANAGED,
    enforceSSL: true,
    // Long retention: a DLQ entry is a bug report. 14d is the SQS maximum.
    retentionPeriod: cdk.Duration.days(14),
  });

  const queue = new sqs.Queue(scope, id, {
    fifo: true,
    // Explicitly off: we supply our own dedup id (LINE's webhookEventId), which
    // is stable across redeliveries even when the body is re-serialised.
    contentBasedDeduplication: false,
    // Per-conversation dedup + throughput quota, so one chatty group chat
    // cannot consume the whole queue's FIFO throughput budget.
    deduplicationScope: sqs.DeduplicationScope.MESSAGE_GROUP,
    fifoThroughputLimit: sqs.FifoThroughputLimit.PER_MESSAGE_GROUP_ID,
    encryption: sqs.QueueEncryption.SQS_MANAGED,
    enforceSSL: true,
    visibilityTimeout: props.consumerTimeout.plus(cdk.Duration.seconds(60)),
    // Short retention on the live queue: a chat reply that lands hours late is
    // worse than no reply, so let stale work expire into the DLQ instead.
    retentionPeriod: props.retentionPeriod ?? cdk.Duration.hours(6),
    deadLetterQueue: { queue: deadLetterQueue, maxReceiveCount: props.maxReceiveCount ?? 3 },
  });

  return Object.freeze({ queue, deadLetterQueue });
};
