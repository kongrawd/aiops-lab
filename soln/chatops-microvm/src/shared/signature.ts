import { createHmac, timingSafeEqual } from 'node:crypto';
import { validateSignature as validateLineSignature } from '@line/bot-sdk';
import { err, ok, type Result } from './fp';
import type { WebhookMapping } from './mapping';

export type SignatureError = 'missing-header' | 'malformed-header' | 'mismatch';

/**
 * Generic HMAC check driven by the mapping, for non-LINE platforms.
 *
 * Two details that are easy to get wrong and both matter:
 *
 *  1. The HMAC covers the **raw** body bytes, never `JSON.stringify(JSON.parse(body))`.
 *     API Gateway may hand us a base64 payload, so callers decode once and pass
 *     the original string through untouched.
 *  2. Comparison is `timingSafeEqual`. On a public, unauthenticated endpoint a
 *     byte-at-a-time compare is a usable oracle for forging a signature.
 */
const verifyGeneric = (
  mapping: WebhookMapping,
  rawBody: string,
  provided: string,
  channelSecret: string,
): Result<true, SignatureError> => {
  const prefix = mapping.signature.prefix ?? '';
  if (!provided.startsWith(prefix)) return err('malformed-header');

  const expected = createHmac(mapping.signature.algorithm, channelSecret)
    .update(rawBody)
    .digest(mapping.signature.encoding);

  const a = Buffer.from(provided.slice(prefix.length), 'utf8');
  const b = Buffer.from(expected, 'utf8');
  // timingSafeEqual throws on length mismatch, which would itself leak a bit;
  // compare lengths first and report the same error either way.
  return a.length === b.length && timingSafeEqual(a, b) ? ok(true as const) : err('mismatch');
};

/**
 * Verify a webhook signature. Pure, synchronous, no I/O.
 *
 * LINE goes through the official SDK's `validateSignature` rather than our own
 * HMAC: it is the vendor's own definition of the check, so it stays correct if
 * LINE ever changes the scheme. Other mappings fall back to the generic path.
 */
export const verifySignature = (
  mapping: WebhookMapping,
  rawBody: string,
  headers: Readonly<Record<string, string | undefined>>,
  channelSecret: string,
): Result<true, SignatureError> => {
  const provided = headers[mapping.signature.header];
  if (provided === undefined || provided.length === 0) return err('missing-header');

  return mapping.id === 'line'
    ? validateLineSignature(rawBody, channelSecret, provided)
      ? ok(true as const)
      : err('mismatch')
    : verifyGeneric(mapping, rawBody, provided, channelSecret);
};
