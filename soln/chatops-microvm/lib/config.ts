/**
 * Deploy-time configuration for the ChatOps microVM stack.
 *
 * Everything here is infrastructure shape. Runtime behaviour of the agent
 * (which LLM, which search backend, which tools) lives in
 * `src/agent/config/providers.json` so it can be reviewed and changed
 * without touching the topology.
 */

export interface EdgeConfig {
  /**
   * Custom domain served by CloudFront, e.g. `chatops.example.com`.
   * Omit to use the generated `*.cloudfront.net` domain.
   */
  readonly domainName?: string;
  /**
   * ACM certificate ARN for `domainName`. MUST live in us-east-1 because
   * CloudFront only reads certificates from that region.
   */
  readonly certificateArn?: string;
  /**
   * ARN of an existing WAFv2 web ACL with `Scope=CLOUDFRONT` (so, created in
   * us-east-1). Bring-your-own keeps this stack region-agnostic.
   */
  readonly wafWebAclArn?: string;
  /**
   * Optional shared-secret header injected by CloudFront and verified by the
   * ingest function, so the HTTP API cannot be usefully called directly.
   *
   * Trade-off: the value is rendered into the CloudFront distribution config,
   * which is readable by anyone with `cloudfront:GetDistributionConfig`. It is
   * defence-in-depth only — the LINE HMAC signature is the real authenticator.
   * Leave undefined to skip it.
   */
  readonly originVerifyHeaderValue?: string;
}

export interface AgentRuntimeConfig {
  /** Wall-clock budget for one agent run. Lambda hard max is 900s. */
  readonly timeoutSeconds?: number;
  /** Memory (MB). Also scales CPU, which pi's tool loop is sensitive to. */
  readonly memoryMb?: number;
  /** `/tmp` size (MB), 512–10240. This is the agent's whole writable workspace. */
  readonly ephemeralStorageMb?: number;
  /** Ceiling on simultaneous agent microVMs fed from the queue. */
  readonly maxConcurrency?: number;
  /**
   * Bedrock model IDs the agent task role may invoke. Used to scope the IAM
   * policy instead of `Resource: "*"`.
   */
  readonly bedrockModelIds?: string[];
}

export interface ProviderSecretsConfig {
  /**
   * Secrets Manager ARN holding a Bedrock API key (`AWS_BEARER_TOKEN_BEDROCK`).
   *
   * The only provider secret the stack needs, and only for the `bedrock-websearch`
   * profile: the `bedrock-mantle` Responses endpoint that serves Web Search
   * authenticates with a bearer token rather than SigV4. Bedrock *inference* rides
   * the execution role and needs nothing.
   */
  readonly bedrockApiKeySecretArn?: string;
}

export interface ChatopsMicrovmConfig {
  readonly edge?: EdgeConfig;
  readonly agent?: AgentRuntimeConfig;
  readonly providerSecrets?: ProviderSecretsConfig;
  /**
   * Fallback LINE channel credentials, used when a webhook `destination` has no
   * row in the bot-config table. Handy for a single-channel deployment.
   */
  readonly defaultChannel?: {
    /** Secrets Manager ARN, plain text = LINE channel secret. */
    readonly channelSecretArn: string;
    /** Secrets Manager ARN, plain text = LINE channel access token (long-lived). */
    readonly channelAccessTokenArn: string;
    /** Provider profile name from `providers.json`. */
    readonly profile?: string;
  };
}
