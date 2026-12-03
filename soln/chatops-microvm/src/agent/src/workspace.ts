import { cp, mkdir, writeFile } from 'node:fs/promises';
import { existsSync } from 'node:fs';
import type { SearchSpec } from './providers';

/**
 * Prepares the writable filesystem the agent runs in.
 *
 * The Lambda microVM's root filesystem is read-only apart from `/tmp`, and pi
 * needs to write in three places: its config dir, its session store, and the
 * project it is working on. So the image ships a read-only template at
 * `/opt/pi/agent` and the first invocation in a microVM copies it to `/tmp`.
 *
 * That copy is per-microVM, not per-invocation — a warm container skips it. It is
 * also why `ephemeralStorageSize` is raised in the stack: `/tmp` is the whole
 * workspace, not a scratch area.
 */

export const PI_TEMPLATE_DIR = '/opt/pi/agent';
export const PI_HOME = '/tmp/pi/agent';
export const WORKSPACE_DIR = '/tmp/workspace';

/** Extensions live in the template image; only the enabled ones get copied in. */
const EXTENSION_SOURCE = '/opt/pi/extensions';

export interface Workspace {
  readonly piHome: string;
  readonly cwd: string;
  readonly env: Readonly<Record<string, string>>;
}

export const prepareWorkspace = async (search: SearchSpec): Promise<Workspace> => {
  if (!existsSync(PI_HOME)) {
    await mkdir(PI_HOME, { recursive: true });
    await cp(PI_TEMPLATE_DIR, PI_HOME, { recursive: true });
  }
  await mkdir(WORKSPACE_DIR, { recursive: true });

  // The web-search tool is copied in only when the profile asks for it, so a
  // profile with `search.backend: "none"` has no way to reach the internet
  // through a tool — the capability is absent, not merely unused.
  const extDir = `${PI_HOME}/extensions/websearch`;
  if (search.backend !== 'none' && !existsSync(extDir)) {
    await mkdir(`${PI_HOME}/extensions`, { recursive: true });
    await cp(`${EXTENSION_SOURCE}/websearch`, extDir, { recursive: true });
  }

  return Object.freeze({
    piHome: PI_HOME,
    cwd: WORKSPACE_DIR,
    env: {
      // pi resolves its config, auth and sessions relative to this.
      PI_CODING_AGENT_DIR: PI_HOME,
      // Nothing should be resolving `~` on a read-only root.
      HOME: '/tmp',
      // No update checks, no package updates, no version ping. Startup network
      // calls are pure added latency and a needless failure mode in a Lambda.
      PI_OFFLINE: '1',
      PI_SKIP_VERSION_CHECK: '1',
      // Tell the search extension which backend to use, so the extension itself
      // carries no configuration and the profile stays the single source of truth.
      CHATOPS_SEARCH_BACKEND: search.backend,
      ...(search.model === undefined ? {} : { CHATOPS_SEARCH_MODEL: search.model }),
      ...(search.region === undefined ? {} : { CHATOPS_SEARCH_REGION: search.region }),
      ...(search.searchContextSize === undefined
        ? {}
        : { CHATOPS_SEARCH_CONTEXT_SIZE: search.searchContextSize }),
      // Stringly-typed because env vars are; the extension compares to 'true' so
      // an unset value fails closed (no external web access).
      CHATOPS_SEARCH_EXTERNAL_WEB: String(search.externalWebAccess === true),
    },
  });
};

/**
 * Writes the per-job project instructions pi reads at startup.
 *
 * `AGENTS.md` is the supported way to give pi standing context, so channel-level
 * system prompts land there rather than being prepended to every user message —
 * which keeps them out of the conversation transcript and out of the token cost
 * of each turn's user message.
 */
export const writeAgentsMd = async (systemPrompt: string | undefined): Promise<void> => {
  const preamble = [
    '# ChatOps agent',
    '',
    'You are answering a chat message from an operator. Constraints:',
    '',
    '- Reply in plain text. The chat client renders no markdown tables or HTML.',
    '- Be brief: a chat window, not a report. Lead with the answer.',
    '- You are in a disposable sandbox. Nothing you write here persists.',
    '- Never print credentials, tokens, or full ARNs of secrets.',
  ].join('\n');

  await writeFile(
    `${WORKSPACE_DIR}/AGENTS.md`,
    systemPrompt === undefined ? `${preamble}\n` : `${preamble}\n\n## Channel instructions\n\n${systemPrompt}\n`,
    'utf8',
  );
};
