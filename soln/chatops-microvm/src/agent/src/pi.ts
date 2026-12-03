import { spawn } from 'node:child_process';
import { createInterface } from 'node:readline';
import { err, ok, type Result } from '../../shared/fp';

/**
 * Runs the pi coding agent as a child process and reduces its event stream to a
 * single answer.
 *
 * Why `--mode json` rather than `-p` (print mode):
 *   - print mode gives us the final text and nothing else; JSON mode gives every
 *     event, so tool calls are observable in CloudWatch. For an agent that can run
 *     `bash` against an AWS account, "what did it actually do" is not optional.
 *   - it is a line-delimited stream, so we can emit progress and enforce a
 *     deadline without waiting for the process to exit.
 *
 * Why a subprocess rather than pi's SDK: process isolation. A runaway tool loop is
 * killed with a signal, and a crash in the agent cannot take the Lambda handler —
 * and therefore the SQS acknowledgement — down with it.
 */

export interface PiRunResult {
  readonly text: string;
  /** Tool names in call order, for the audit log. */
  readonly toolCalls: readonly string[];
  readonly usage?: Readonly<Record<string, unknown>>;
}

export interface PiRunOptions {
  readonly prompt: string;
  readonly cwd: string;
  readonly args: readonly string[];
  readonly env: Readonly<Record<string, string>>;
  /** Hard wall-clock budget, derived from the Lambda's remaining time. */
  readonly timeoutMs: number;
  /** Called for each tool call, so a long run can report progress to the user. */
  readonly onToolCall?: (toolName: string) => void;
}

/** Minimal shape of the JSONL events we care about; pi emits many more. */
interface PiEvent {
  readonly type: string;
  readonly message?: {
    readonly role?: string;
    readonly content?: readonly { readonly type?: string; readonly text?: string }[];
  };
  readonly toolName?: string;
  readonly usage?: Readonly<Record<string, unknown>>;
}

/** Concatenates the text blocks of a completed assistant message. */
const assistantText = (event: PiEvent): string =>
  event.message?.role === 'assistant'
    ? (event.message.content ?? [])
        .filter((c) => c.type === 'text' && typeof c.text === 'string')
        .map((c) => c.text as string)
        .join('')
    : '';

export const runPi = async (options: PiRunOptions): Promise<Result<PiRunResult, string>> => {
  const child = spawn(
    'pi',
    [...options.args, '--mode', 'json', '-p', options.prompt],
    {
      cwd: options.cwd,
      env: { ...process.env, ...options.env },
      stdio: ['ignore', 'pipe', 'pipe'],
    },
  );

  // Accumulate the *last* assistant message rather than every one: pi emits one
  // per turn, and intermediate turns are usually "now I'll check X", which is
  // noise in a chat reply.
  const state = { text: '', usage: undefined as PiRunResult['usage'] };
  const toolCalls: string[] = [];
  const stderr: string[] = [];

  child.stderr.on('data', (d: Buffer) => {
    // Bounded: a chatty stderr must not become the reason we run out of memory.
    if (stderr.length < 200) stderr.push(d.toString('utf8'));
  });

  const lines = createInterface({ input: child.stdout, crlfDelay: Infinity });
  lines.on('line', (line) => {
    if (line.length === 0) return;
    let event: PiEvent;
    try {
      event = JSON.parse(line) as PiEvent;
    } catch {
      return; // Not our protocol; ignore rather than fail the run.
    }
    if (event.type === 'message_end') {
      const text = assistantText(event);
      if (text.length > 0) state.text = text;
      return;
    }
    if (event.type === 'tool_execution_start' && typeof event.toolName === 'string') {
      toolCalls.push(event.toolName);
      options.onToolCall?.(event.toolName);
      return;
    }
    if (event.type === 'agent_end' && event.usage !== undefined) state.usage = event.usage;
  });

  const exit = await new Promise<{ code: number | null; timedOut: boolean }>((resolve) => {
    // SIGTERM first so pi can flush its session file; SIGKILL only if it hangs.
    const timer = setTimeout(() => {
      child.kill('SIGTERM');
      setTimeout(() => child.kill('SIGKILL'), 5_000).unref();
      resolve({ code: null, timedOut: true });
    }, options.timeoutMs);

    child.once('close', (code) => {
      clearTimeout(timer);
      resolve({ code, timedOut: false });
    });
    child.once('error', () => {
      clearTimeout(timer);
      resolve({ code: -1, timedOut: false });
    });
  });

  // A timeout with partial output is still worth returning: a truncated answer
  // beats "the bot said nothing".
  if (exit.timedOut) {
    return state.text.length > 0
      ? ok({ text: `${state.text}\n\n(stopped: time limit reached)`, toolCalls, usage: state.usage })
      : err('agent timed out before producing an answer');
  }
  if (exit.code !== 0) {
    return err(`pi exited ${exit.code}: ${stderr.join('').slice(-1500)}`);
  }
  return state.text.length > 0 ? ok({ text: state.text, toolCalls, usage: state.usage }) : err('agent produced no answer');
};
