import * as cdk from 'aws-cdk-lib/core';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import { Construct } from 'constructs';

export interface StateStores {
  /** Per-LINE-channel wiring: which secrets, which provider profile, who may use it. */
  readonly botConfigTable: dynamodb.ITable;
  /** Per-conversation state: rate-limit counters and idempotency markers. */
  readonly conversationTable: dynamodb.ITable;
}

/**
 * All persistent state in one factory so the retention/removal policy story is
 * visible in a single place.
 *
 * Why DynamoDB and not the reference implementation's `config.json` baked into
 * the bundle: bot config holds secret *ARNs* and an allowlist, both of which
 * change more often than code and must be editable without a deploy.
 */
export const createStateStores = (scope: Construct, id: string): StateStores => {
  const botConfigTable = new dynamodb.TableV2(scope, `${id}BotConfig`, {
    // Partition key is the LINE webhook's `destination` — the bot's own user id.
    // That is the only channel identifier present in every webhook payload.
    partitionKey: { name: 'destination', type: dynamodb.AttributeType.STRING },
    billing: dynamodb.Billing.onDemand(),
    // Config is operator-authored and not reproducible from code: never destroy.
    removalPolicy: cdk.RemovalPolicy.RETAIN,
    pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true },
  });

  const conversationTable = new dynamodb.TableV2(scope, `${id}Conversations`, {
    partitionKey: { name: 'conversationId', type: dynamodb.AttributeType.STRING },
    // Sort key separates the record kinds sharing one conversation partition,
    // e.g. `ratelimit#<window>`. One partition per conversation keeps every read
    // for a turn inside a single item collection.
    sortKey: { name: 'sk', type: dynamodb.AttributeType.STRING },
    billing: dynamodb.Billing.onDemand(),
    // TTL, because rate-limit windows and idempotency markers are worthless once
    // expired and we should not pay to store them.
    timeToLiveAttribute: 'expiresAt',
    removalPolicy: cdk.RemovalPolicy.DESTROY,
  });

  return Object.freeze({ botConfigTable, conversationTable });
};
