import { readSecret } from '../../shared/botConfig';
import { err, ok, type Result } from '../../shared/fp';
import profiles from '../config/providers.json';

/**
 * Turns a provider profile into "the env and argv to launch pi with".
 *
 * The point of the indirection: the queue carries a profile *name*, so switching a
 * channel between `bedrock`, `bedrock-websearch` and `readonly-triage` is a DynamoDB
 * edit, and adding a profile is a JSON edit. No deploy, no code change, and the
 * router and edge stay entirely ignorant of models.
 */

interface CredentialSpec {
  readonly kind: 'execution-role' | 'secret';
  /** Env var pi reads the credential from, e.g. `AWS_BEARER_TOKEN_BEDROCK`. */
  readonly envVar?: string;
  /** Env var holding the *ARN* of the secret. CDK sets it; the value is never in git. */
  readonly secretArnEnv?: string;
}

export interface SearchSpec {
  /**
   * `bedrock` is the only backend. Third-party search vendors were dropped on
   * purpose: search then needs no new AWS resource and no vendor account, and the
   * agent's only egress is to Bedrock.
   */
  readonly backend: 'none' | 'bedrock';
  /**
   * Model for the *search* call, independent of the reasoning model. Must be one of
   * Bedrock's supported OpenAI GPT models, since that is where the built-in
   * `web_search` tool is served.
   */
  readonly model?: string;
  /** Web Search is regional: us-east-1, us-east-2, us-west-2, us-gov-west-1. */
  readonly region?: string;
  /** Observation budget: low ≈ 5, medium ≈ 11, high ≈ 25. Each costs input tokens. */
  readonly searchContextSize?: 'low' | 'medium' | 'high';
  /**
   * `false` keeps retrieval inside the AWS boundary (Bedrock's web index + cache)
   * and needs no extra IAM permission. `true` additionally lets Fetch reach the live
   * internet on a cache miss, which requires `bedrock-websearch:ExternalWebAccess`
   * *and* accepts a data-exfiltration path: an agent can encode data into a URL it
   * then asks to fetch.
   */
  readonly externalWebAccess?: boolean;
  readonly credentials?: CredentialSpec;
}

export interface ProviderProfile {
  readonly description?: string;
  readonly llm: {
    readonly provider: string;
    readonly model: string;
    readonly thinking?: 'off' | 'minimal' | 'low' | 'medium' | 'high' | 'xhigh';
  };
  readonly credentials: CredentialSpec;
  readonly search: SearchSpec;
  readonly tools: readonly string[];
}

/** How pi should be invoked for one job. */
export interface LaunchSpec {
  readonly args: readonly string[];
  readonly env: Readonly<Record<string, string>>;
  readonly search: SearchSpec;
}

const PROFILES = profiles as unknown as Readonly<Record<string, ProviderProfile>>;

export const getProfile = (name: string): Result<ProviderProfile, string> => {
  // `_comment` is documentation inside the JSON; it is not a profile.
  const profile = name === '_comment' ? undefined : PROFILES[name];
  return profile === undefined
    ? err(`unknown provider profile "${name}"; have: ${Object.keys(PROFILES).filter((k) => k !== '_comment').join(', ')}`)
    : ok(profile);
};

/**
 * Resolve a credential spec to env vars.
 *
 * `execution-role` returns nothing on purpose: Lambda already exports
 * `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` / `AWS_SESSION_TOKEN`, and pi's
 * Bedrock provider picks up ambient AWS credentials. Not minting or storing a
 * key is the whole reason this is the default profile.
 */
const credentialEnv = async (spec: CredentialSpec): Promise<Readonly<Record<string, string>>> => {
  if (spec.kind === 'execution-role') return {};
  if (spec.envVar === undefined || spec.secretArnEnv === undefined) {
    throw new Error('secret credential spec needs both envVar and secretArnEnv');
  }
  const arn = process.env[spec.secretArnEnv];
  if (arn === undefined) {
    throw new Error(`${spec.secretArnEnv} is not set — the stack did not wire this secret`);
  }
  return { [spec.envVar]: await readSecret(arn) };
};

export const toLaunchSpec = async (profile: ProviderProfile): Promise<LaunchSpec> => {
  const llmEnv = await credentialEnv(profile.credentials);
  const searchEnv =
    profile.search.credentials === undefined ? {} : await credentialEnv(profile.search.credentials);

  return Object.freeze({
    args: [
      '--provider',
      profile.llm.provider,
      '--model',
      profile.llm.model,
      ...(profile.llm.thinking === undefined ? [] : ['--thinking', profile.llm.thinking]),
      // Explicit tool allowlist rather than pi's defaults: this is the blast-radius
      // control. `readonly-triage` drops bash/write/edit purely by shortening it.
      '--tools',
      profile.tools.join(','),
    ],
    env: { ...llmEnv, ...searchEnv },
    search: profile.search,
  });
};
