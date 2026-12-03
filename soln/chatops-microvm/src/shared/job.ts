import type { NormalizedEvent } from './mapping';

/**
 * What the ingest function puts on the intake queue.
 *
 * The raw body is carried verbatim (already signature-verified) so the router
 * owns *all* interpretation. Ingest stays a dumb, fast authenticator — the only
 * component on LINE's 2-second clock — and any change to filtering or
 * normalisation ships without touching the public endpoint.
 */
export interface IntakeMessage {
  readonly kind: 'intake';
  readonly channelId: string;
  /** Mapping id resolved at ingest, so the router does not re-read config to parse. */
  readonly mappingId: string;
  /** One raw platform event, exactly as received. */
  readonly rawEvent: unknown;
  /** Dedup id ingest used, echoed for tracing. */
  readonly eventId: string;
  readonly receivedAt: number;
}

/**
 * What the router puts on the agent queue: platform-neutral and self-contained,
 * so the agent needs no knowledge of LINE and one DynamoDB read at most.
 */
export interface AgentJob {
  readonly kind: 'agent-job';
  readonly channelId: string;
  readonly conversationId: string;
  readonly event: NormalizedEvent;
  /** Prompt after prefix-stripping — what actually goes to the model. */
  readonly prompt: string;
  /** Provider profile name resolved from bot config. */
  readonly profile: string;
  readonly systemPrompt?: string;
  readonly channelAccessTokenArn: string;
  readonly enqueuedAt: number;
}

/**
 * What the router and the agent put on the response queue.
 *
 * Design decision: nothing except the intake function talks to the chat platform.
 * Both directions of the channel — signature verification inbound, message
 * delivery outbound — live in one component, which buys three things:
 *
 *  - one place to add a platform. A new channel needs an inbound mapping and one
 *    outbound client, both owned by the same function.
 *  - the agent loses the ability to message users. It is the component running
 *    LLM-authored `bash`, and it now holds no channel credential at all, so a
 *    prompt injection cannot turn it into a mouthpiece for the bot account.
 *  - delivery becomes retryable. A failed push is an SQS redelivery with a DLQ
 *    behind it, instead of a lost answer in the middle of a 15-minute Lambda.
 */
export interface OutboundMessage {
  readonly kind: 'outbound';
  /** Which bot is speaking — selects the credential. */
  readonly channelId: string;
  /** Which channel client to use, e.g. `line`. */
  readonly mappingId: string;
  readonly conversationId: string;
  readonly channelAccessTokenArn: string;
  /** `typing` is the "thinking" indicator; `text` is an actual message. */
  readonly intent: 'typing' | 'text';
  readonly text?: string;
  /**
   * Reply token, when the message is a direct answer to an inbound event. The
   * intake function only uses it while it is plausibly still alive and otherwise
   * falls back to a push, so callers can always supply it.
   */
  readonly replyToken?: string;
  /** 1:1 chat id; the typing indicator addresses a user, not a conversation. */
  readonly userId?: string;
  /** Set by the producer so the consumer can judge reply-token freshness. */
  readonly createdAt: number;
}

/**
 * SQS FIFO ordering key. One group per conversation is the whole reason these are
 * FIFO queues: turns within a conversation are serialised — inbound *and*
 * outbound, so a later answer cannot overtake an earlier one — while unrelated
 * conversations still run in parallel.
 *
 * Group ids are limited to 128 chars of a restricted alphabet, so ids are
 * sanitised rather than passed through.
 */
export const groupIdFor = (channelId: string, conversationId: string): string =>
  `${channelId}:${conversationId}`.replace(/[^A-Za-z0-9:_-]/g, '_').slice(0, 128);
