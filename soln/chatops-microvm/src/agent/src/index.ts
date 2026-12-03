import { SqsFifoPartialProcessorAsync, processPartialResponse } from '@aws-lambda-powertools/batch';
import { Logger } from '@aws-lambda-powertools/logger';
import type { Context, SQSHandler, SQSRecord } from 'aws-lambda';
import type { AgentJob } from '../../shared/job';
import * as outbox from '../../shared/outbox';
import { runPi } from './pi';
import { getProfile, toLaunchSpec } from './providers';
import { prepareWorkspace, writeAgentsMd } from './workspace';

/**
 * Stage 3 — the agent microVM.
 *
 * Lambda already runs each concurrent execution in its own Firecracker microVM
 * with an isolated kernel and filesystem, which is exactly the sandbox an agent
 * holding `bash` needs. Using it directly, rather than managing microVMs, means the
 * isolation boundary is the platform's rather than ours.
 *
 * Properties that follow from that and are load-bearing:
 *   - `/tmp` is per-microVM and discarded, so a run leaves nothing behind.
 *   - the execution role is the only ambient credential, so blast radius is an IAM
 *     policy rather than a code review.
 *   - concurrency is capped on the event source mapping, so a message storm cannot
 *     fan out into unbounded model spend.
 *   - it holds **no channel credential**. Answers go onto the response queue and
 *     the intake function delivers them, so a prompt injection that fully owns this
 *     process still cannot speak as the bot.
 */

const logger = new Logger({ serviceName: 'chatops-agent' });

// `skipGroupOnError` semantics: a failed job fails the rest of *its* conversation,
// preserving order, while other conversations in the batch still complete.
const processor = new SqsFifoPartialProcessorAsync();

/** Leave room to enqueue the answer after the agent stops thinking. */
const REPLY_BUDGET_MS = 15_000;

const reply = (job: AgentJob, text: string): Promise<void> =>
  outbox.send({
    channelId: job.channelId,
    mappingId: job.event.mappingId,
    conversationId: job.conversationId,
    channelAccessTokenArn: job.channelAccessTokenArn,
    intent: 'text',
    text,
    // No reply token: by the time an agent run finishes the token is long expired,
    // so the intake function will push. Omitting it makes that explicit.
  });

const handleJob = async (record: SQSRecord, context: Context): Promise<void> => {
  const job = JSON.parse(record.body) as AgentJob;
  logger.appendKeys({ conversationId: job.conversationId, profile: job.profile });

  const profile = getProfile(job.profile);
  if (!profile.ok) {
    // A configuration error, not a transient one: tell the human and ack, because
    // retrying will fail identically on the way to the DLQ.
    logger.error('bad profile', { reason: profile.error });
    await reply(job, 'This channel is misconfigured; ask an operator to check its provider profile.');
    return;
  }

  const launch = await toLaunchSpec(profile.value);
  const workspace = await prepareWorkspace(launch.search);
  await writeAgentsMd(job.systemPrompt);

  // Derive the deadline from Lambda's own clock rather than a constant: the queue
  // may have handed us this message late in a warm container's life, and being
  // killed mid-run means the user gets nothing at all.
  const timeoutMs = Math.max(5_000, context.getRemainingTimeInMillis() - REPLY_BUDGET_MS);
  logger.info('agent start', { queueLatencyMs: Date.now() - job.enqueuedAt, timeoutMs });

  const result = await runPi({
    prompt: job.prompt,
    cwd: workspace.cwd,
    args: launch.args,
    env: { ...workspace.env, ...launch.env },
    timeoutMs,
    // Every tool call is logged. An agent with `bash` against an AWS account needs
    // an audit trail, and this is it.
    onToolCall: (toolName) => logger.info('tool call', { toolName }),
  });

  if (!result.ok) {
    logger.error('agent failed', { reason: result.error });
    // Short and non-leaking: stderr can contain paths and partial credentials, so
    // the detail stays in CloudWatch and only the first line reaches the user.
    await reply(job, `Sorry, I could not finish that: ${result.error.split('\n')[0]?.slice(0, 200)}`);
    return;
  }

  logger.info('agent done', { tools: result.value.toolCalls, usage: result.value.usage });
  await reply(job, result.value.text);
};

/**
 * Wraps a job so an unexpected throw still *acknowledges* the message.
 *
 * This looks like swallowing errors; it is a deliberate trade forced by FIFO. A
 * failed record stays unacknowledged, and SQS will not deliver anything else in the
 * same message group until its visibility timeout expires — which here is the agent
 * timeout plus a minute, so **one failure blocks that conversation for 16 minutes**,
 * and roughly 32 before the message reaches the DLQ.
 *
 * For chat that is worse than losing the message. The human is right there and will
 * re-ask, which is a better retry mechanism than a silent 16-minute stall, and it
 * avoids paying twice for an LLM run that may already have half-completed.
 *
 * So: tell the user, log loudly for the operator, and ack. Genuine
 * infrastructure failures still surface — the outbound path keeps its retries and
 * its DLQ, because delivering an answer we already paid for is worth retrying.
 */
const handleJobSafely = async (record: SQSRecord, context: Context): Promise<void> => {
  try {
    await handleJob(record, context);
  } catch (e) {
    const reason = e instanceof Error ? e.message : String(e);
    logger.error('unhandled agent failure, acking to avoid blocking the conversation', { reason });
    try {
      const job = JSON.parse(record.body) as AgentJob;
      await reply(job, 'Something went wrong on my side. Please try again.');
    } catch (notifyError) {
      // Nothing left to do: the outbound queue is the retryable path and it failed.
      logger.error('could not notify user of failure', { reason: String(notifyError) });
    }
  }
};

export const handler: SQSHandler = async (event, context) =>
  processPartialResponse(event, (record: SQSRecord) => handleJobSafely(record, context), processor, {
    context,
  });
