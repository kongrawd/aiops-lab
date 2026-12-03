import { DynamoDBClient } from '@aws-sdk/client-dynamodb';
import { DynamoDBDocumentClient, UpdateCommand } from '@aws-sdk/lib-dynamodb';
import { err, ok, type Result } from './fp';

const ddb = DynamoDBDocumentClient.from(new DynamoDBClient({}));

/**
 * Per-conversation hourly quota, enforced with a single conditional atomic
 * counter.
 *
 * Why native DynamoDB rather than a token bucket in memory: agent Lambdas are
 * many short-lived microVMs, so in-process counters are meaningless. `ADD` plus a
 * `ConditionExpression` gives an exact, race-free check in one round trip — no
 * read-then-write window a burst of concurrent webhooks could slip through.
 *
 * The window is a fixed hourly bucket rather than a sliding window: it costs one
 * item instead of a per-request item collection, and for "stop a runaway agent
 * loop" a fixed bucket is accurate enough.
 */
export const withinQuota = async (
  conversationId: string,
  hourlyLimit: number,
): Promise<Result<number, 'exceeded' | 'disabled'>> => {
  if (hourlyLimit <= 0) return err('disabled');

  const table = process.env.CONVERSATION_TABLE;
  if (table === undefined) return ok(0); // No table configured: quota is opt-in.

  const windowStart = Math.floor(Date.now() / 3_600_000);
  try {
    const res = await ddb.send(
      new UpdateCommand({
        TableName: table,
        Key: { conversationId, sk: `ratelimit#${windowStart}` },
        UpdateExpression: 'ADD #c :one SET #ttl = :ttl',
        // Rejects the write when the counter is already at the limit, so the
        // increment and the check are one indivisible operation.
        ConditionExpression: 'attribute_not_exists(#c) OR #c < :limit',
        ExpressionAttributeNames: { '#c': 'count', '#ttl': 'expiresAt' },
        ExpressionAttributeValues: {
          ':one': 1,
          ':limit': hourlyLimit,
          // TTL two windows out, so DynamoDB reclaims spent buckets for us.
          ':ttl': (windowStart + 2) * 3600,
        },
        ReturnValues: 'UPDATED_NEW',
      }),
    );
    return ok(Number(res.Attributes?.count ?? 1));
  } catch (e) {
    if (e instanceof Error && e.name === 'ConditionalCheckFailedException') return err('exceeded');
    throw e;
  }
};
