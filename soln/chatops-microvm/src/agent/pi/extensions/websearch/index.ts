import type { ExtensionAPI } from '@earendil-works/pi-coding-agent';
import { Type } from 'typebox';

/**
 * pi extension registering a `web_search` tool backed by **Amazon Bedrock's
 * built-in Web Search**.
 *
 * pi's built-in tools are filesystem and shell only, so live web access is a
 * capability we add. Adding it as a *tool* rather than a bash helper means it is
 * governed by the profile's tool allowlist and appears in the audit log like any
 * other tool call.
 *
 * Bedrock is the only backend. Third-party search vendors were deliberately
 * dropped: search then needs no new AWS resource, no vendor account, and no egress
 * to anyone but Bedrock — everything stays a plain HTTPS call from inside the
 * microVM.
 *
 * Two constraints come from the service, and only the first is a real limit:
 *
 *  1. Web Search is served on the `bedrock-mantle` Responses endpoint for Bedrock's
 *     supported OpenAI GPT models, so the *search call* names one of those. It says
 *     nothing about the agent's reasoning model — the search is a separate request,
 *     so a Claude-on-Bedrock agent uses this happily.
 *  2. It is regional: `us-east-1`, `us-east-2`, `us-west-2`, `us-gov-west-1`. A
 *     Lambda outside those regions simply calls across regions.
 *
 * The file is only copied into the agent's pi directory when the active profile
 * enables search — with `backend: "none"` the tool does not exist at all, rather
 * than existing and refusing.
 */

interface ResponsesPayload {
  readonly output_text?: string;
  readonly output?: readonly {
    readonly content?: readonly {
      readonly text?: string;
      readonly annotations?: readonly {
        readonly type?: string;
        readonly title?: string;
        readonly url?: string;
      }[];
    }[];
  }[];
}

/**
 * Extract the grounded answer and append its sources.
 *
 * The citations are not decoration: the model's prose alone is not auditable, and
 * grounding the answer is the entire reason for searching.
 */
const formatAnswer = (payload: ResponsesPayload): string => {
  const blocks = (payload.output ?? []).flatMap((o) => o.content ?? []);
  const text =
    payload.output_text ??
    blocks
      .map((c) => c.text ?? '')
      .join('\n')
      .trim();

  const sources = blocks
    .flatMap((c) => c.annotations ?? [])
    .filter((a) => a.type === 'url_citation')
    .map((a) => `- ${a.title ?? ''}: ${a.url ?? ''}`);

  return sources.length === 0 ? text : `${text}\n\nSources:\n${[...new Set(sources)].join('\n')}`;
};

const searchBedrock = async (query: string, signal: AbortSignal): Promise<string> => {
  // Falls back to the Lambda's own region, which is only correct when that region
  // offers Web Search; the profile sets `region` explicitly otherwise.
  const region = process.env.CHATOPS_SEARCH_REGION ?? process.env.AWS_REGION ?? 'us-west-2';

  // Bearer token, not SigV4: that is what the mantle endpoint documents. This is the
  // one reason the profile needs a secret at all, while Bedrock *inference* rides
  // the Lambda execution role.
  const bearer = process.env.AWS_BEARER_TOKEN_BEDROCK ?? '';
  if (bearer.length === 0) {
    throw new Error('AWS_BEARER_TOKEN_BEDROCK is not set; Bedrock Web Search needs a Bedrock API key');
  }

  const res = await fetch(`https://bedrock-mantle.${region}.api.aws/openai/v1/responses`, {
    method: 'POST',
    signal,
    headers: { 'content-type': 'application/json', authorization: `Bearer ${bearer}` },
    body: JSON.stringify({
      model: process.env.CHATOPS_SEARCH_MODEL ?? 'openai.gpt-5.6-terra',
      input: query,
      tools: [
        {
          type: 'web_search',
          // Observation budget: low ≈ 5, medium ≈ 11, high ≈ 25. Each observation
          // costs input tokens, so `low` is the default.
          search_context_size: process.env.CHATOPS_SEARCH_CONTEXT_SIZE ?? 'low',
          // Set explicitly, always. Omitting it leaves the API default of `true`,
          // and every Fetch then fails its authorization check before the cache is
          // read — silently degrading results behind an HTTP 200.
          external_web_access: process.env.CHATOPS_SEARCH_EXTERNAL_WEB === 'true',
        },
      ],
    }),
  });

  if (!res.ok) throw new Error(`Bedrock web search ${res.status}: ${await res.text()}`);
  return formatAnswer((await res.json()) as ResponsesPayload);
};

export default function (pi: ExtensionAPI) {
  // Registering nothing is the correct behaviour for `none`: a tool that always
  // errors just trains the model to keep retrying it.
  if ((process.env.CHATOPS_SEARCH_BACKEND ?? 'none') !== 'bedrock') return;

  pi.registerTool({
    name: 'web_search',
    label: 'Web search',
    description:
      'Search the live web for current information, grounded in Amazon Bedrock\'s web index. ' +
      'Use for anything time-sensitive, recently released, or otherwise outside your training ' +
      'data. Returns sources — cite them in your answer.',
    parameters: Type.Object({
      query: Type.String({ description: 'Search query in natural language' }),
    }),
    async execute(_toolCallId, params, signal) {
      const query = String((params as { query: string }).query ?? '').trim();
      if (query.length === 0) {
        return { content: [{ type: 'text', text: 'Empty query.' }], details: {} };
      }
      try {
        return {
          content: [{ type: 'text', text: await searchBedrock(query, signal) }],
          details: { backend: 'bedrock', query },
        };
      } catch (e) {
        // Return the failure as a tool result rather than throwing: the model can
        // then answer without search instead of the whole run dying.
        return {
          content: [
            { type: 'text', text: `Search failed: ${e instanceof Error ? e.message : String(e)}` },
          ],
          details: { backend: 'bedrock', query, failed: true },
        };
      }
    },
  });
}
