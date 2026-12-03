import * as cdk from 'aws-cdk-lib/core';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as iam from 'aws-cdk-lib/aws-iam';
import { Construct } from 'constructs';
import { AGENT_TIMEOUT, createAgentRuntime } from './agent-runtime';
import type { ChatopsMicrovmConfig } from './config';
import { createFifoJobQueue } from './queues';
import { createRouter, ROUTER_TIMEOUT } from './router';
import { createStateStores } from './state';
import { createWebhookEdge, INTAKE_TIMEOUT } from './webhook-edge';

export interface ChatopsMicrovmStackProps extends cdk.StackProps {
  readonly config?: ChatopsMicrovmConfig;
}

/**
 * ChatOps: chat webhook ➜ agent in a microVM.
 *
 *   LINE ──► CloudFront ──► HTTP API ──► IntakeFn      verify HMAC, ack in <2s
 *                                            │   ▲
 *                                     IntakeQueue    ResponseQueue.fifo
 *                                       .fifo │   ▲
 *                                            ▼   │
 *                                        RouterFn ┤  filter, authorise, quota
 *                                            │    │  (drops never reach the agent)
 *                                      AgentQueue │
 *                                       .fifo │   │
 *                                            ▼   │
 *                                        AgentFn ─┘  container Lambda running pi
 *
 * Every user-visible message flows back out through IntakeFn, so it is the single
 * gateway to the chat platform in both directions. The router and the agent hold no
 * channel access token — notably the agent, which runs LLM-authored `bash`.
 *
 * The shape is dictated by two hard constraints that pull in opposite directions:
 * the platform demands an HTTP 200 within 2 seconds, and an agent turn takes
 * seconds to minutes. Everything between the two queues exists to reconcile that.
 *
 * Three concerns are deliberately kept as data rather than code:
 *   - *which platform*  — the inbound webhook mapping (`src/shared/mappings/*.json`)
 *   - *which model*      — provider profiles (`src/agent/config/providers.json`)
 *   - *which channel*    — the bot-config DynamoDB table
 * so onboarding a channel, switching models, or adding a platform is a config
 * change rather than a deploy.
 */
export class ChatopsMicrovmStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: ChatopsMicrovmStackProps = {}) {
    super(scope, id, props);
    const config = props.config ?? {};

    const state = createStateStores(this, 'State');

    // Queue visibility timeouts are derived from each consumer's timeout, so the
    // two can never drift into double-processing.
    const intake = createFifoJobQueue(this, 'IntakeQueue', { consumerTimeout: ROUTER_TIMEOUT });
    // Outbound. Same FIFO grouping as inbound, so a conversation's replies are
    // delivered in the order they were produced.
    const responses = createFifoJobQueue(this, 'ResponseQueue', {
      consumerTimeout: INTAKE_TIMEOUT,
      // Chat delivery is worth retrying harder than an agent run: it is cheap, and
      // the failure mode is a user who never gets their answer.
      maxReceiveCount: 5,
    });

    const agentJobs = createFifoJobQueue(this, 'AgentQueue', {
      consumerTimeout: cdk.Duration.seconds(config.agent?.timeoutSeconds ?? AGENT_TIMEOUT.toSeconds()),
      // One retry only. An agent run costs real money, so a job that fails twice is
      // far more likely to be a bad request than a transient fault.
      maxReceiveCount: 2,
    });

    const edge = createWebhookEdge(this, 'Webhook', {
      edge: config.edge,
      intakeQueue: intake.queue,
      responseQueue: responses.queue,
      botConfigTableName: state.botConfigTable.tableName,
      defaultChannelSecretArn: config.defaultChannel?.channelSecretArn,
      defaultChannelAccessTokenArn: config.defaultChannel?.channelAccessTokenArn,
      grantIngest: (fn) => {
        intake.queue.grantSendMessages(fn);
        state.botConfigTable.grantReadData(fn);
        // Both channel credentials live here and nowhere else: the secret to verify
        // inbound signatures, and the token to deliver outbound messages.
        grantSecretRead('Intake', fn, [
          config.defaultChannel?.channelSecretArn,
          config.defaultChannel?.channelAccessTokenArn,
        ]);
      },
    });

    const router = createRouter(this, 'Router', {
      intakeQueue: intake.queue,
      agentQueue: agentJobs.queue,
      responseQueue: responses.queue,
      botConfigTable: state.botConfigTable,
      conversationTable: state.conversationTable,
      defaultChannelSecretArn: config.defaultChannel?.channelSecretArn,
      defaultChannelAccessTokenArn: config.defaultChannel?.channelAccessTokenArn,
      defaultProfile: config.defaultChannel?.profile,
    });

    const agent = createAgentRuntime(this, 'Agent', {
      agentQueue: agentJobs.queue,
      responseQueue: responses.queue,
      botConfigTable: state.botConfigTable,
      config: config.agent,
      providerSecrets: config.providerSecrets,
    });

    // Only provider credentials here. Channel tokens are deliberately absent from
    // both the router and the agent — see the intake function.
    grantSecretRead('Agent', agent.function, [config.providerSecrets?.bedrockApiKeySecretArn]);

    // A message in either DLQ means a webhook was accepted and silently never
    // answered — the one failure mode a user notices and we cannot see from the
    // outside. Alarm on the first one.
    [
      { name: 'IntakeDlq', queue: intake.deadLetterQueue },
      { name: 'AgentDlq', queue: agentJobs.deadLetterQueue },
      { name: 'ResponseDlq', queue: responses.deadLetterQueue },
    ].forEach(({ name, queue }) => {
      new cloudwatch.Alarm(this, `${name}NotEmpty`, {
        metric: queue.metricApproximateNumberOfMessagesVisible({ period: cdk.Duration.minutes(5) }),
        threshold: 0,
        evaluationPeriods: 1,
        comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
        alarmDescription: `${name} has messages: a chat request was accepted and never answered.`,
      });
    });

    new cdk.CfnOutput(this, 'WebhookUrl', {
      value: edge.webhookUrl,
      description: 'Paste into LINE Developers console → Messaging API → Webhook URL',
    });
    new cdk.CfnOutput(this, 'BotConfigTableName', {
      value: state.botConfigTable.tableName,
      description: 'Add one item per LINE channel; see README for the item shape',
    });
    new cdk.CfnOutput(this, 'DistributionId', { value: edge.distribution.distributionId });
  }
}

/**
 * Grants read on a set of possibly-undefined secret ARNs.
 *
 * Written as one statement over imported ARNs rather than
 * `Secret.fromSecretCompleteArn(...).grantRead(fn)` per secret, because that
 * creates a construct (and a policy statement) per secret and trips the 10 KB
 * inline-policy limit surprisingly quickly once several channels are configured.
 */
const grantSecretRead = (
  label: string,
  grantee: iam.IGrantable,
  arns: readonly (string | undefined)[],
): void => {
  const resources = arns.filter((a): a is string => a !== undefined);
  if (resources.length === 0) return;
  grantee.grantPrincipal.addToPrincipalPolicy(
    new iam.PolicyStatement({
      sid: `${label}ReadSecrets`,
      actions: ['secretsmanager:GetSecretValue', 'secretsmanager:DescribeSecret'],
      // Suffix wildcard: Secrets Manager appends a random 6-character suffix, and a
      // config that omits it would otherwise silently deny at runtime.
      resources: resources.map((a) => (a.endsWith('*') ? a : `${a}*`)),
    }),
  );
};
