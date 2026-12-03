import * as cdk from 'aws-cdk-lib/core';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as nodejs from 'aws-cdk-lib/aws-lambda-nodejs';
import * as sources from 'aws-cdk-lib/aws-lambda-event-sources';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { Construct } from 'constructs';
import * as path from 'node:path';

export interface RouterProps {
  readonly intakeQueue: sqs.IQueue;
  readonly agentQueue: sqs.IQueue;
  /** Outbound path: the router never calls the chat platform itself. */
  readonly responseQueue: sqs.IQueue;
  readonly botConfigTable: dynamodb.ITable;
  readonly conversationTable: dynamodb.ITable;
  /**
   * Fallbacks used when a channel has no row in the bot-config table. The router
   * resolves config too (not just the intake function), so it needs these or a
   * single-channel deployment fails with "no credentials configured".
   */
  readonly defaultChannelSecretArn?: string;
  readonly defaultChannelAccessTokenArn?: string;
  readonly defaultProfile?: string;
}

export const ROUTER_TIMEOUT = cdk.Duration.seconds(30);

/**
 * Stage 2 — the filter, between the two queues.
 *
 * Its whole justification is cost asymmetry. Deciding "this is an unfollow event /
 * a sticker / an unauthorised user / over quota" costs milliseconds of a small
 * zip-packaged Lambda. Making the *agent* decide costs a container cold start plus
 * a model call. So every drop happens here.
 *
 * It is also where the human gets acknowledged — a typing indicator or a refusal —
 * so the user sees a response before the agent has thought about anything. Those
 * messages go onto the response queue rather than to the platform directly, which is
 * why this function holds no channel access token.
 */
export const createRouter = (
  scope: Construct,
  id: string,
  props: RouterProps,
): nodejs.NodejsFunction => {
  const fn = new nodejs.NodejsFunction(scope, id, {
    entry: path.join(__dirname, '..', 'src', 'router', 'index.ts'),
    handler: 'handler',
    runtime: lambda.Runtime.NODEJS_22_X,
    architecture: lambda.Architecture.ARM_64,
    // Enough for a couple of DynamoDB round trips and one LINE API call.
    memorySize: 512,
    // Generous relative to the work, because the acknowledgement call to LINE is
    // the one unpredictable dependency here.
    timeout: ROUTER_TIMEOUT,
    logGroup: new logs.LogGroup(scope, `${id}Logs`, {
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    }),
    tracing: lambda.Tracing.ACTIVE,
    environment: {
      AGENT_QUEUE_URL: props.agentQueue.queueUrl,
      RESPONSE_QUEUE_URL: props.responseQueue.queueUrl,
      BOT_CONFIG_TABLE: props.botConfigTable.tableName,
      CONVERSATION_TABLE: props.conversationTable.tableName,
      POWERTOOLS_SERVICE_NAME: 'chatops-router',
      POWERTOOLS_LOG_LEVEL: 'INFO',
      ...(props.defaultChannelSecretArn
        ? { DEFAULT_CHANNEL_SECRET_ARN: props.defaultChannelSecretArn }
        : {}),
      ...(props.defaultChannelAccessTokenArn
        ? { DEFAULT_CHANNEL_ACCESS_TOKEN_ARN: props.defaultChannelAccessTokenArn }
        : {}),
      ...(props.defaultProfile ? { DEFAULT_PROFILE: props.defaultProfile } : {}),
    },
    bundling: {
      minify: true,
      sourceMap: true,
      format: nodejs.OutputFormat.ESM,
      target: 'node22',
      // See the intake function: pin the SDK into the bundle rather than inheriting
      // whatever version the managed runtime currently ships.
      bundleAwsSDK: true,
      // Some AWS SDK transitive deps still emit CJS interop calls under ESM.
      banner:
        "import{createRequire}from'node:module';const require=createRequire(import.meta.url);",
    },
  });

  props.botConfigTable.grantReadData(fn);
  // Read *and* write: the quota counter is an atomic conditional update on this table.
  props.conversationTable.grantReadWriteData(fn);
  props.agentQueue.grantSendMessages(fn);
  // Send-only on the response queue: the router can ask for a message to be
  // delivered but cannot read the channel token or call the platform.
  props.responseQueue.grantSendMessages(fn);

  fn.addEventSource(
    new sources.SqsEventSource(props.intakeQueue, {
      // Small batches keep a single poisoned record's blast radius small while
      // still amortising the invocation overhead over several events — a LINE
      // webhook often carries more than one.
      batchSize: 10,
      // No maxBatchingWindow: SQS does not support one on FIFO queues. FIFO
      // batching is already grouped by MessageGroupId instead.
      // Filtering is cheap, so allow real parallelism across conversations. FIFO
      // grouping still serialises each individual conversation.
      maxConcurrency: 20,
      // Paired with SqsFifoPartialProcessorAsync in the handler: only genuinely
      // failed records (and the rest of their message group) are retried.
      reportBatchItemFailures: true,
    }),
  );

  return fn;
};
