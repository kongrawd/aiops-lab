import { createHmac } from 'node:crypto';
import { chunkText } from '../src/shared/fp';
import {
  channelIdOf,
  conversationIdOf,
  decide,
  extractEvents,
  normalizeEvent,
  toPrompt,
  type WebhookMapping,
} from '../src/shared/mapping';
import { verifySignature } from '../src/shared/signature';
import lineMappingJson from '../src/shared/mappings/line.json';

/**
 * These tests need no AWS and no network, which is the payoff of keeping the
 * decision logic pure: signature verification, normalisation and the filter are
 * all total functions over plain data.
 */
const line = lineMappingJson as unknown as WebhookMapping;
const SECRET = 'test-channel-secret';

const sign = (body: string): string => createHmac('sha256', SECRET).update(body).digest('base64');

const webhook = (events: unknown[]) => ({ destination: 'Ubot123', events });

const textEvent = (text: string, overrides: Record<string, unknown> = {}) => ({
  type: 'message',
  message: { type: 'text', id: '1', text },
  webhookEventId: 'evt-1',
  replyToken: 'rt-1',
  timestamp: 1700000000000,
  source: { type: 'user', userId: 'Uuser1' },
  deliveryContext: { isRedelivery: false },
  ...overrides,
});

describe('signature verification', () => {
  it('accepts a correctly signed body', () => {
    const body = JSON.stringify(webhook([textEvent('hi')]));
    expect(verifySignature(line, body, { 'x-line-signature': sign(body) }, SECRET).ok).toBe(true);
  });

  it('rejects a tampered body', () => {
    const body = JSON.stringify(webhook([textEvent('hi')]));
    const signature = sign(body);
    const tampered = JSON.stringify(webhook([textEvent('rm -rf /')]));
    const result = verifySignature(line, tampered, { 'x-line-signature': signature }, SECRET);
    expect(result).toEqual({ ok: false, error: 'mismatch' });
  });

  it('rejects a missing header rather than defaulting to allow', () => {
    expect(verifySignature(line, '{}', {}, SECRET)).toEqual({ ok: false, error: 'missing-header' });
  });

  it('is sensitive to re-serialisation, which is why the raw body is used', () => {
    // Same JSON value, different bytes. If the pipeline ever re-serialised the body
    // before verifying, this is the failure it would produce.
    const body = '{"destination":"Ubot123","events":[]}';
    const reserialised = JSON.stringify(JSON.parse(body));
    expect(verifySignature(line, body, { 'x-line-signature': sign(body) }, SECRET).ok).toBe(true);
    expect(verifySignature(line, `${reserialised} `, { 'x-line-signature': sign(body) }, SECRET).ok).toBe(false);
  });
});

describe('mapping-driven normalisation', () => {
  it('reads the channel id from the envelope', () => {
    expect(channelIdOf(line, webhook([]))).toBe('Ubot123');
  });

  it('treats an empty events array as the platform verification ping', () => {
    expect(extractEvents(line, webhook([]))).toHaveLength(0);
    expect(line.emptyEventsIsChallenge).toBe(true);
  });

  it('prefers group over room over user for the conversation id', () => {
    const group = textEvent('hi', { source: { type: 'group', groupId: 'Cgroup', userId: 'Uuser1' } });
    const room = textEvent('hi', { source: { type: 'room', roomId: 'Rroom', userId: 'Uuser1' } });
    // Group chats must share one thread, or every member gets a private answer.
    expect(conversationIdOf(line, group)).toBe('Cgroup');
    expect(conversationIdOf(line, room)).toBe('Rroom');
    expect(conversationIdOf(line, textEvent('hi'))).toBe('Uuser1');
  });

  it('produces a platform-neutral event', () => {
    const result = normalizeEvent(line, 'Ubot123', textEvent('deploy status'), 'fallback');
    expect(result.ok).toBe(true);
    if (!result.ok) return;
    expect(result.value).toMatchObject({
      mappingId: 'line',
      channelId: 'Ubot123',
      eventId: 'evt-1',
      eventType: 'message',
      messageType: 'text',
      text: 'deploy status',
      userId: 'Uuser1',
      conversationId: 'Uuser1',
      isRedelivery: false,
    });
  });

  it('fails an event with no conversation id, since a reply could never be delivered', () => {
    const result = normalizeEvent(line, 'Ubot123', { type: 'message', message: { type: 'text', text: 'x' } }, 'f');
    expect(result.ok).toBe(false);
  });
});

describe('router filter', () => {
  const normalize = (raw: unknown) => {
    const r = normalizeEvent(line, 'Ubot123', raw, 'fallback');
    if (!r.ok) throw new Error(r.error);
    return r.value;
  };

  it('accepts a text message', () => {
    expect(decide(line, normalize(textEvent('hello'))).ok).toBe(true);
  });

  it('drops event types the mapping does not accept', () => {
    const unfollow = { type: 'unfollow', webhookEventId: 'e', source: { userId: 'Uuser1' } };
    expect(decide(line, normalize(unfollow))).toEqual({
      ok: false,
      error: { kind: 'event-type', eventType: 'unfollow' },
    });
  });

  it('drops unsupported message types so the agent never boots for a sticker', () => {
    const sticker = textEvent('', { message: { type: 'sticker', id: '2', stickerId: '52002734' } });
    expect(decide(line, normalize(sticker))).toEqual({
      ok: false,
      error: { kind: 'message-type', messageType: 'sticker' },
    });
  });

  it('drops platform redeliveries', () => {
    const redelivered = textEvent('hi', { deliveryContext: { isRedelivery: true } });
    expect(decide(line, normalize(redelivered))).toEqual({ ok: false, error: { kind: 'redelivery' } });
  });

  it('honours a command prefix and strips it from the prompt', () => {
    const scoped: WebhookMapping = { ...line, commandPrefix: '/ops' };
    expect(decide(scoped, normalize(textEvent('chit chat')))).toEqual({
      ok: false,
      error: { kind: 'prefix', prefix: '/ops' },
    });
    const command = normalize(textEvent('/ops list ec2'));
    expect(decide(scoped, command).ok).toBe(true);
    expect(toPrompt(scoped, command)).toBe('list ec2');
  });
});

describe('chunkText', () => {
  it('leaves short text alone', () => {
    expect(chunkText('short', 100)).toEqual(['short']);
  });

  it('splits on paragraph boundaries before hard-cutting', () => {
    const chunks = chunkText(`${'a'.repeat(30)}\n\n${'b'.repeat(30)}`, 40);
    expect(chunks).toHaveLength(2);
    expect(chunks.every((c) => c.length <= 40)).toBe(true);
  });

  it('hard-cuts a single oversized paragraph rather than dropping it', () => {
    const chunks = chunkText('x'.repeat(250), 100);
    expect(chunks).toHaveLength(3);
    expect(chunks.join('')).toHaveLength(250);
  });
});
