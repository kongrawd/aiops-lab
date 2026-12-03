import * as cdk from 'aws-cdk-lib/core';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as sources from 'aws-cdk-lib/aws-lambda-event-sources';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { Construct } from 'constructs';
import * as path from 'node:path';
import type { AgentRuntimeConfig, ProviderSecretsConfig } from './config';

export interface AgentRuntimeProps {
  readonly agentQueue: sqs.IQueue;
  /** Outbound path. The agent gets send-only access, never a channel token. */
  readonly responseQueue: sqs.IQueue;
  readonly botConfigTable: dynamodb.ITable;
  readonly config?: AgentRuntimeConfig;
  readonly providerSecrets?: ProviderSecretsConfig;
}

export interface AgentRuntime {
  readonly function: lambda.DockerImageFunction;
  readonly timeout: cdk.Duration;
}

export const AGENT_TIMEOUT = cdk.Duration.minutes(15);

/**
 * Stage 3 — the agent, as a container-image Lambda.
 *
 * "microVM" is not a metaphor here: every concurrent Lambda execution already runs
 * in its own Firecracker microVM with an isolated kernel, filesystem and network
 * namespace. For an agent that holds a `bash` tool that is precisely the sandbox
 * you want, and using Lambda's directly means the isolation boundary is the
 * platform's rather than something we maintain.
 *
 * The three properties this design leans on:
 *   - `/tmp` is per-microVM and discarded, so a run leaves nothing behind.
 *   - the execution role is the only ambient credential, so blast radius is an IAM
 *     policy review rather than a code review.
 *   - `maxConcurrency` on the event source caps how many microVMs a message storm
 *     can start, which is the only real brake on runaway model spend.
 *   - it holds no channel credential; answers leave via the response queue.
 */
export const createAgentRuntime = (
  scope: Construct,
  id: string,
  props: AgentRuntimeProps,
): AgentRuntime => {
  const cfg = props.config ?? {};
  const timeout = cdk.Duration.seconds(cfg.timeoutSeconds ?? AGENT_TIMEOUT.toSeconds());

  const fn = new lambda.DockerImageFunction(scope, id, {
    // Build context is `src/` so the image can also carry `shared/`, which the
    // agent reuses rather than duplicating.
    code: lambda.DockerImageCode.fromImageAsset(path.join(__dirname, '..', 'src'), {
      file: path.join('agent', 'Dockerfile'),
    }),
    architecture: lambda.Architecture.ARM_64,
    // Memory buys CPU, and an agent loop is CPU-bound between model calls
    // (JSON parsing, file I/O, spawning tools). Under ~2 GB the loop, not the
    // model, becomes the bottleneck.
    memorySize: cfg.memoryMb ?? 3008,
    timeout,
    // `/tmp` is the entire writable workspace: pi's config, its session store and
    // whatever the agent checks out or writes. The 512 MB default runs out fast.
    ephemeralStorageSize: cdk.Size.mebibytes(cfg.ephemeralStorageMb ?? 4096),
    logGroup: new logs.LogGroup(scope, `${id}Logs`, {
      // Longer than the other functions': this log is the audit trail of every
      // tool the agent ran.
      retention: logs.RetentionDays.THREE_MONTHS,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    }),
    tracing: lambda.Tracing.ACTIVE,
    environment: {
      BOT_CONFIG_TABLE: props.botConfigTable.tableName,
      RESPONSE_QUEUE_URL: props.responseQueue.queueUrl,
      // Powertools reads these; setting them here avoids per-function code config.
      POWERTOOLS_SERVICE_NAME: 'chatops-agent',
      POWERTOOLS_LOG_LEVEL: 'INFO',
      // Secret ARN, never a secret value. `providers.json` names the env var it
      // expects, so a profile can be added without touching this file.
      ...(props.providerSecrets?.bedrockApiKeySecretArn
        ? { BEDROCK_API_KEY_SECRET_ARN: props.providerSecrets.bedrockApiKeySecretArn }
        : {}),
    },
  });

  props.botConfigTable.grantReadData(fn);
  // Send-only. This is the component running LLM-authored `bash`, so it can ask for
  // a message to be delivered but holds no credential that lets it speak as the bot.
  props.responseQueue.grantSendMessages(fn);

  // ---- Model access -------------------------------------------------------
  // Scoped to named models rather than "*": this role is handed to an LLM that
  // can be prompted by anyone who can message the bot, so the policy is the
  // security boundary.
  const region = cdk.Stack.of(scope).region;
  const account = cdk.Stack.of(scope).account;
  const modelIds = cfg.bedrockModelIds ?? ['anthropic.claude-sonnet-5*', 'anthropic.claude-opus-5*'];
  fn.addToRolePolicy(
    new iam.PolicyStatement({
      sid: 'BedrockInvoke',
      actions: ['bedrock:InvokeModel', 'bedrock:InvokeModelWithResponseStream', 'bedrock:Converse', 'bedrock:ConverseStream'],
      resources: modelIds.flatMap((m) => [
        `arn:aws:bedrock:${region}::foundation-model/${m}`,
        // Cross-region inference profiles (`global.*` / `us.*`) are account-owned
        // resources and need their own ARN form, or every call is denied.
        `arn:aws:bedrock:${region}:${account}:inference-profile/*`,
        `arn:aws:bedrock:*::foundation-model/${m}`,
      ]),
    }),
  );

  // ---- Web search ---------------------------------------------------------
  // Bedrock's built-in Web Search. `ExternalWebAccess` is deliberately NOT granted:
  // profiles set `external_web_access: false`, which keeps retrieval inside the AWS
  // boundary and closes the exfiltration path where an agent encodes data into a URL
  // it then asks to fetch.
  fn.addToRolePolicy(
    new iam.PolicyStatement({
      sid: 'BedrockWebSearch',
      actions: ['bedrock-websearch:InvokeSearch', 'bedrock-websearch:InvokeFetch'],
      resources: ['*'],
    }),
  );


  // ---- Queue wiring -------------------------------------------------------
  fn.addEventSource(
    new sources.SqsEventSource(props.agentQueue, {
      // One job per invocation. Batching would mean a single slow conversation
      // holds the whole batch's visibility timeout, and partial-batch bookkeeping
      // buys nothing when each item takes minutes.
      batchSize: 1,
      // The brake on runaway spend: at most this many agent microVMs alive at once,
      // regardless of how many messages arrive.
      maxConcurrency: cfg.maxConcurrency ?? 5,
      reportBatchItemFailures: true,
    }),
  );

  return Object.freeze({ function: fn, timeout });
};
