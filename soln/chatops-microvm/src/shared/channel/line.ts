import { messagingApi } from '@line/bot-sdk';
import { chunkText } from '../fp';

/**
 * Outbound side of LINE, on top of the official SDK's generated
 * `MessagingApiClient` — typed request/response models, correct base URLs, and
 * vendor-maintained when the API changes.
 *
 * Design decision: the inbound webhook shape is configuration (`mapping.ts`)
 * but the outbound side is code, because the hard parts here are behavioural —
 * reply-token expiry, the 5-message cap, the 5000-character cap, ordering — and
 * a template DSL expresses none of them.
 *
 * Clients are cached per access token: constructing one per invocation would
 * throw away the keep-alive connection pool on every warm call.
 */
const clients = new Map<string, messagingApi.MessagingApiClient>();

const clientFor = (channelAccessToken: string): messagingApi.MessagingApiClient => {
  const existing = clients.get(channelAccessToken);
  if (existing !== undefined) return existing;
  const created = new messagingApi.MessagingApiClient({ channelAccessToken });
  clients.set(channelAccessToken, created);
  return created;
};

/** LINE caps a text message at 5000 chars and a single send at 5 message objects. */
const MAX_TEXT = 5000;
const MAX_MESSAGES = 5;

const textMessages = (text: string): messagingApi.TextMessage[] =>
  chunkText(text, MAX_TEXT).map((t) => ({ type: 'text', text: t }));

/**
 * Show the "typing" indicator.
 *
 * Worth the extra call: the agent may think for a minute, and with no visible
 * signal a user assumes the bot is broken and re-sends — which, because of FIFO
 * grouping, queues behind the very run they are waiting for.
 *
 * Only valid in 1:1 chats; LINE rejects it for groups and rooms, so a failure
 * here is swallowed rather than failing the job.
 */
export const showTyping = async (
  accessToken: string,
  userId: string,
  seconds = 60,
): Promise<void> => {
  await clientFor(accessToken)
    .showLoadingAnimation({
      chatId: userId,
      // Must be a multiple of 5, max 60.
      loadingSeconds: Math.min(60, Math.max(5, Math.round(seconds / 5) * 5)),
    })
    .catch(() => undefined);
};

/**
 * Reply using the inbound event's token: free, and threaded to the message.
 * The token is single-use and expires about a minute after the webhook, so this
 * is only usable for the immediate acknowledgement — never for agent output.
 */
export const reply = async (accessToken: string, replyToken: string, text: string): Promise<void> => {
  await clientFor(accessToken).replyMessage({
    replyToken,
    messages: textMessages(text).slice(0, MAX_MESSAGES),
  });
};

/**
 * Push to a conversation. This is the path agent output must take, because by
 * the time the agent finishes the reply token is long gone.
 */
export const push = async (accessToken: string, to: string, text: string): Promise<void> => {
  const messages = textMessages(text);
  // Sequential, not Promise.all: LINE preserves the order of separate requests,
  // and a parallel burst is the quickest way to trip the per-channel rate limit.
  for (let i = 0; i < messages.length; i += MAX_MESSAGES) {
    await clientFor(accessToken).pushMessage({ to, messages: messages.slice(i, i + MAX_MESSAGES) });
  }
};
