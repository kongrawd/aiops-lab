import { DynamoDBClient } from '@aws-sdk/client-dynamodb';
import { DynamoDBDocumentClient, GetCommand } from '@aws-sdk/lib-dynamodb';
import { getSecret } from '@aws-lambda-powertools/parameters/secrets';
import { err, memoizeAsync, ok, type Result } from './fp';
import type { WebhookMapping } from './mapping';
import lineMapping from './mappings/line.json';
import genericMapping from './mappings/generic-hmac.json';

/**
 * Mappings that ship with the image. A bot-config row selects one by name via
 * `mapping`, or supplies its own inline object via `mappingOverride` — the
 * escape hatch that lets a new platform be onboarded without a deploy.
 *
 * `line` is the default when a row names nothing.
 */
export const BUILTIN_MAPPINGS: Readonly<Record<string, WebhookMapping>> = Object.freeze({
  line: lineMapping as unknown as WebhookMapping,
  'generic-hmac': genericMapping as unknown as WebhookMapping,
});

export const DEFAULT_MAPPING_ID = 'line';

/** One row of the bot-config table, plus resolved defaults. */
export interface BotConfig {
  readonly channelId: string;
  readonly mapping: WebhookMapping;
  readonly channelSecretArn: string;
  readonly channelAccessTokenArn: string;
  /** Provider profile name from the agent's `providers.json`. */
  readonly profile: string;
  /** Extra system prompt appended for this channel. */
  readonly systemPrompt?: string;
  /**
   * If present, only these user ids may drive the agent. Absent = open to
   * everyone who can message the bot, which is almost never what you want in
   * production — the README calls this out.
   */
  readonly allowedUserIds?: readonly string[];
  /** Max agent runs per conversation per hour. 0 disables the agent for the channel. */
  readonly hourlyQuota: number;
  readonly enabled: boolean;
}

const ddb = DynamoDBDocumentClient.from(new DynamoDBClient({}));

/** How long a fetched secret stays usable in this microVM, in seconds. */
const SECRET_MAX_AGE_SECONDS = 300;

/**
 * Secret reads go through Powertools' parameters utility rather than a
 * hand-rolled cache: it already handles in-memory TTL caching, concurrent-call
 * coalescing and transform/decode, and it is the AWS-supported way to do this.
 *
 * 5 minutes is the trade-off — long enough that a busy channel makes roughly one
 * Secrets Manager call per microVM lifetime, short enough that a credential
 * rotation takes effect without a redeploy.
 */
export const readSecret = async (secretArn: string): Promise<string> => {
  const value = await getSecret<string>(secretArn, { maxAge: SECRET_MAX_AGE_SECONDS });
  if (typeof value !== 'string' || value.length === 0) {
    throw new Error(`secret ${secretArn} has no string value`);
  }
  return value.trim();
};

const resolveMapping = (row: Record<string, unknown> | undefined): WebhookMapping => {
  const override = row?.mappingOverride;
  // An inline override is trusted as data only — `mapping.ts` reads paths, it
  // never evaluates code, so a bad override degrades to dropped events.
  if (override !== null && typeof override === 'object') return override as WebhookMapping;
  const name = typeof row?.mapping === 'string' ? row.mapping : DEFAULT_MAPPING_ID;
  return BUILTIN_MAPPINGS[name] ?? BUILTIN_MAPPINGS[DEFAULT_MAPPING_ID]!;
};

const loadRow = memoizeAsync(
  60_000,
  async (channelId: string): Promise<Record<string, unknown> | undefined> => {
    const table = process.env.BOT_CONFIG_TABLE;
    if (table === undefined) return undefined;
    const res = await ddb.send(new GetCommand({ TableName: table, Key: { destination: channelId } }));
    return res.Item;
  },
);

/**
 * Resolve the config for a channel id taken from the webhook body.
 *
 * Note the ordering: the channel id comes from an **unverified** body, because
 * we need it to pick the secret we are about to verify with. That is safe — an
 * attacker choosing a different `destination` only changes which secret their
 * forgery is checked against, and they still cannot produce a valid HMAC.
 */
export const resolveBotConfig = async (channelId: string): Promise<Result<BotConfig, string>> => {
  const row = await loadRow(channelId);

  const channelSecretArn =
    (typeof row?.channelSecretArn === 'string' ? row.channelSecretArn : undefined) ??
    process.env.DEFAULT_CHANNEL_SECRET_ARN;
  const channelAccessTokenArn =
    (typeof row?.channelAccessTokenArn === 'string' ? row.channelAccessTokenArn : undefined) ??
    process.env.DEFAULT_CHANNEL_ACCESS_TOKEN_ARN;

  if (channelSecretArn === undefined || channelAccessTokenArn === undefined) {
    return err(`no credentials configured for channel ${channelId}`);
  }
  if (row?.enabled === false) return err(`channel ${channelId} is disabled`);

  return ok({
    channelId,
    mapping: resolveMapping(row),
    channelSecretArn,
    channelAccessTokenArn,
    profile: typeof row?.profile === 'string' ? row.profile : (process.env.DEFAULT_PROFILE ?? 'bedrock'),
    systemPrompt: typeof row?.systemPrompt === 'string' ? row.systemPrompt : undefined,
    allowedUserIds: Array.isArray(row?.allowedUserIds)
      ? (row.allowedUserIds as unknown[]).filter((v): v is string => typeof v === 'string')
      : undefined,
    hourlyQuota: typeof row?.hourlyQuota === 'number' ? row.hourlyQuota : 60,
    enabled: true,
  });
};
