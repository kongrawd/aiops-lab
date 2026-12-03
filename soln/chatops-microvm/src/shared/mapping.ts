import { getArray, getBoolean, getNumber, getString, firstString } from './path';
import { err, ok, type Result } from './fp';

/**
 * The webhook mapping: how to read *this platform's* webhook body.
 *
 * Design decision: the inbound shape is configuration, the outbound reply is
 * code. Inbound varies wildly per platform but is only ever "read these paths",
 * which a mapping expresses well. Outbound involves retries, chunking and
 * rate-limit handling, which a template DSL expresses badly — so channel clients
 * stay in TypeScript (`channel/line.ts`).
 *
 * Mappings are plain JSON so the same record can be shipped in-repo
 * (`mappings/line.json`, the default) or pasted into a bot-config row to onboard
 * a new platform without a deploy.
 */
export interface WebhookMapping {
  readonly id: string;

  /** How to prove the request came from the platform. */
  readonly signature: {
    /** Lowercase header name carrying the signature. */
    readonly header: string;
    readonly algorithm: 'sha256' | 'sha1' | 'sha512';
    readonly encoding: 'base64' | 'hex';
    /** Stripped before comparison, e.g. `sha256=` for GitHub-style headers. */
    readonly prefix?: string;
  };

  /** Path to the events array. Empty string means "the body is one event". */
  readonly eventsPath: string;
  /** Path to the receiving bot's id — the bot-config table key. */
  readonly channelIdPath?: string;
  /** An empty events array is the platform's endpoint-verification ping (LINE's "Verify"). */
  readonly emptyEventsIsChallenge?: boolean;

  /** Per-event field paths. Only `type` is required. */
  readonly fields: {
    readonly type: string;
    /** Stable per-event id; becomes the SQS dedup id. Falls back to a body hash. */
    readonly id?: string;
    readonly messageType?: string;
    readonly text?: string;
    readonly replyToken?: string;
    readonly userId?: string;
    readonly timestamp?: string;
    /** Ordered candidates. First non-empty wins: group → room → user for LINE. */
    readonly conversationId: readonly string[];
    readonly redelivery?: string;
  };

  /** What deserves an agent run. Anything outside these lists is dropped. */
  readonly accept: {
    readonly eventTypes: readonly string[];
    readonly messageTypes: readonly string[];
  };
  /** Only handle messages starting with this, e.g. `/ops`. Omit to handle all. */
  readonly commandPrefix?: string;
  /** Reply when the event type is fine but the message type is not. Omit to stay silent. */
  readonly unsupportedReply?: string;
}

/** Platform-neutral event. The agent never sees a LINE-shaped object. */
export interface NormalizedEvent {
  readonly mappingId: string;
  readonly channelId: string;
  readonly eventId: string;
  readonly eventType: string;
  readonly messageType?: string;
  readonly text?: string;
  readonly replyToken?: string;
  readonly userId?: string;
  readonly conversationId: string;
  readonly timestamp?: number;
  readonly isRedelivery: boolean;
}

/** Why the router chose not to run the agent. Carried so decisions are observable. */
export type RejectReason =
  | { readonly kind: 'event-type'; readonly eventType: string }
  | { readonly kind: 'message-type'; readonly messageType?: string }
  | { readonly kind: 'no-text' }
  | { readonly kind: 'prefix'; readonly prefix: string }
  | { readonly kind: 'redelivery' };

/**
 * Normalise one raw event. Pure: no clock, no I/O, no throwing.
 *
 * `channelId` is passed in rather than read per-event because it lives on the
 * envelope, and the ingest function has already used it to pick the secret.
 */
export const normalizeEvent = (
  mapping: WebhookMapping,
  channelId: string,
  raw: unknown,
  fallbackId: string,
): Result<NormalizedEvent, string> => {
  const eventType = getString(raw, mapping.fields.type);
  if (eventType === undefined) return err(`event has no "${mapping.fields.type}"`);

  const conversationId = firstString(raw, mapping.fields.conversationId);
  // No conversation id means we could never deliver an answer, so this is a hard
  // error rather than a filter decision.
  if (conversationId === undefined) return err('event has no conversation id');

  return ok({
    mappingId: mapping.id,
    channelId,
    eventId: getString(raw, mapping.fields.id) ?? fallbackId,
    eventType,
    messageType: getString(raw, mapping.fields.messageType),
    text: getString(raw, mapping.fields.text),
    replyToken: getString(raw, mapping.fields.replyToken),
    userId: getString(raw, mapping.fields.userId),
    conversationId,
    timestamp: getNumber(raw, mapping.fields.timestamp),
    isRedelivery: getBoolean(raw, mapping.fields.redelivery) ?? false,
  });
};

/** Pull the raw events out of a decoded webhook body. */
export const extractEvents = (mapping: WebhookMapping, body: unknown): readonly unknown[] =>
  mapping.eventsPath === '' ? [body] : getArray(body, mapping.eventsPath);

/**
 * Read the conversation id straight off a raw event.
 *
 * Ingest needs this before normalisation (it is the SQS group id) so it lives
 * here next to the mapping rather than being duplicated in the handler.
 */
export const conversationIdOf = (mapping: WebhookMapping, raw: unknown): string | undefined =>
  firstString(raw, mapping.fields.conversationId);

/** Platform event id, or a content hash so redelivery still deduplicates. */
export const eventIdOf = (mapping: WebhookMapping, raw: unknown, fallback: string): string =>
  getString(raw, mapping.fields.id) ?? fallback;

/** Channel id from the envelope, i.e. which bot received this webhook. */
export const channelIdOf = (mapping: WebhookMapping, body: unknown): string | undefined =>
  getString(body, mapping.channelIdPath);

/**
 * The filter that keeps agent microVMs from booting for nothing.
 *
 * This is the whole reason the router sits between two queues: dropping
 * `unfollow`, delivery receipts, stickers and off-prefix chatter here costs a
 * few milliseconds of a 512 MB Lambda, whereas doing it in the agent costs a
 * container cold start and a model call.
 */
export const decide = (
  mapping: WebhookMapping,
  event: NormalizedEvent,
): Result<NormalizedEvent, RejectReason> => {
  if (event.isRedelivery) return err({ kind: 'redelivery' } as const);

  if (!mapping.accept.eventTypes.includes(event.eventType)) {
    return err({ kind: 'event-type', eventType: event.eventType } as const);
  }

  // Only `message` events carry a message type; `follow`/`join`/`postback` are
  // accepted on event type alone.
  if (event.messageType !== undefined && !mapping.accept.messageTypes.includes(event.messageType)) {
    return err({ kind: 'message-type', messageType: event.messageType } as const);
  }

  if (event.eventType === 'message' && event.text === undefined) {
    return err({ kind: 'no-text' } as const);
  }

  const prefix = mapping.commandPrefix;
  if (prefix !== undefined && event.text !== undefined && !event.text.trimStart().startsWith(prefix)) {
    return err({ kind: 'prefix', prefix } as const);
  }

  return ok(event);
};

/** The prompt the agent receives. Strips the command prefix if one is configured. */
export const toPrompt = (mapping: WebhookMapping, event: NormalizedEvent): string => {
  const text = (event.text ?? '').trim();
  const prefix = mapping.commandPrefix;
  return prefix !== undefined && text.startsWith(prefix) ? text.slice(prefix.length).trim() : text;
};
