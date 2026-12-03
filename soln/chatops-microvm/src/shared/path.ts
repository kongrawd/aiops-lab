/**
 * Pure field-path reads — the evaluator for the inbound mapping in `mapping.ts`.
 *
 * Why a 30-line reader instead of JSONPath: the mapping only ever needs "pull a
 * scalar out of a decoded webhook". A tiny reader keeps the ingest bundle small,
 * has no `eval`, and cannot be turned into a code-execution primitive by an
 * operator-supplied mapping — which matters, because mappings are editable in
 * DynamoDB rather than in reviewed code.
 */

/** `source.groupId`, `events[0].message.text` — dots for keys, brackets for indices. */
export const getPath = (root: unknown, path: string): unknown =>
  path
    .replace(/\[(\d+)\]/g, '.$1')
    .split('.')
    .filter((s) => s.length > 0)
    .reduce<unknown>(
      (node, key) =>
        node !== null && typeof node === 'object' ? (node as Record<string, unknown>)[key] : undefined,
      root,
    );

export const getString = (root: unknown, path?: string): string | undefined => {
  const v = path === undefined ? undefined : getPath(root, path);
  return typeof v === 'string' && v.length > 0 ? v : undefined;
};

export const getNumber = (root: unknown, path?: string): number | undefined => {
  const v = path === undefined ? undefined : getPath(root, path);
  return typeof v === 'number' && Number.isFinite(v) ? v : undefined;
};

export const getBoolean = (root: unknown, path?: string): boolean | undefined => {
  const v = path === undefined ? undefined : getPath(root, path);
  return typeof v === 'boolean' ? v : undefined;
};

export const getArray = (root: unknown, path: string): readonly unknown[] => {
  const v = getPath(root, path);
  return Array.isArray(v) ? v : [];
};

/** First path yielding a non-empty string. Used for "group, else room, else user". */
export const firstString = (root: unknown, paths: readonly string[] = []): string | undefined =>
  paths.reduce<string | undefined>((found, p) => found ?? getString(root, p), undefined);
