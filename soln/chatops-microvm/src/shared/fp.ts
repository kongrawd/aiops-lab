/**
 * Small FP kit — only what this codebase uses.
 *
 * Hand-rolled rather than a dependency because the ingest function runs on
 * LINE's 2-second budget, and every dependency is cold-start parse time.
 */

/**
 * Explicit success/failure instead of exceptions.
 *
 * The convention: *pure* functions (signature check, event normalisation,
 * filtering) return `Result` and never throw. Only I/O converts a rejection into
 * a `Result`, at the boundary, via `attempt`. That is what makes the decision
 * logic testable with no AWS and no try/catch.
 */
export type Result<T, E = string> =
  | { readonly ok: true; readonly value: T }
  | { readonly ok: false; readonly error: E };

export const ok = <T>(value: T): Result<T, never> => ({ ok: true, value });
export const err = <E>(error: E): Result<never, E> => ({ ok: false, error });

/**
 * Memoise an async lookup with a TTL.
 *
 * Module scope survives across invocations in a warm microVM, which is exactly
 * the lifetime we want for "the LINE channel secret": long enough to avoid a
 * Secrets Manager call per webhook, short enough that a rotation lands without a
 * redeploy.
 */
export const memoizeAsync = <T>(ttlMs: number, load: (key: string) => Promise<T>) => {
  const cache = new Map<string, { readonly at: number; readonly value: Promise<T> }>();
  return (key: string): Promise<T> => {
    const hit = cache.get(key);
    if (hit && Date.now() - hit.at < ttlMs) return hit.value;
    // Cache the promise, not the resolved value, so concurrent work in one
    // microVM shares a single in-flight request instead of stampeding.
    const value = load(key).catch((e: unknown) => {
      cache.delete(key);
      throw e;
    });
    cache.set(key, { at: Date.now(), value });
    return value;
  };
};

/** Splits long agent output into platform-sized chunks. Pure, so it is unit-tested. */
export const chunkText = (text: string, limit: number): readonly string[] =>
  text.length <= limit
    ? [text]
    : // Prefer breaking on a blank line, then a newline, then hard-cut. Chat
      // clients render a mid-sentence split as a bug, and code fences especially.
      text.split(/\n{2,}/).reduce<string[]>((acc, para) => {
        const last = acc[acc.length - 1];
        if (last !== undefined && last.length + para.length + 2 <= limit) {
          acc[acc.length - 1] = `${last}\n\n${para}`;
          return acc;
        }
        if (para.length <= limit) return [...acc, para];
        const hard = para.match(new RegExp(`[\\s\\S]{1,${limit}}`, 'g')) ?? [];
        return [...acc, ...hard];
      }, []);
