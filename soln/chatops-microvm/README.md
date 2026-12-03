# chatops-microvm

A chat webhook that hands work to an AI agent running in a Firecracker microVM.

LINE is the shipped default channel; the inbound side is mapping-driven, so another
platform is a config change. The agent is [pi](https://pi.dev) running inside a
container-image Lambda, which is already a per-execution microVM — the right sandbox
for an agent that holds a `bash` tool.

Inbound acceptance and reply shapes follow
[wiratc/bedrock-line](https://github.com/wiratc/bedrock-line), rebuilt on CDK with
signature verification, a filter stage, quotas, and provider profiles.

---

## Architecture

```
                       ┌──────────────────────────────────────────┐
LINE platform ───POST──►│ CloudFront   (CDN, WAF hook, custom DNS) │
                       └───────────────────┬──────────────────────┘
                                           │ HTTPS, all viewer headers
                                  ┌────────▼─────────┐
                                  │ API Gateway HTTP │
                                  └────────┬─────────┘
                                           │
                            ┌──────────────▼───────────────┐
                            │  IntakeFn   (Node 22, ARM)   │◄──────────┐
                            │  • verify HMAC over raw body │           │
                            │  • answer 200 in < 2 s       │           │
                            │  • deliver outbound messages │           │
                            └──────────────┬───────────────┘           │
                                           │                            │
                              IntakeQueue.fifo                ResponseQueue.fifo
                                           │                            ▲
                            ┌──────────────▼───────────────┐            │
                            │  RouterFn   (Node 22, ARM)   ├────────────┤
                            │  • normalise via mapping     │            │
                            │  • drop non-actionable events│            │
                            │  • allowlist + hourly quota  │            │
                            │  • ack the human             │            │
                            └──────────────┬───────────────┘            │
                                           │                            │
                              AgentQueue.fifo                           │
                                           │                            │
                            ┌──────────────▼───────────────┐            │
                            │  AgentFn  (container, ARM)   ├────────────┘
                            │  Firecracker microVM         │
                            │  • pi --mode json            │
                            │  • Bedrock / OpenAI          │
                            │  • web search (4 backends)   │
                            └──────────────────────────────┘

Every queue has a FIFO dead-letter queue and a CloudWatch alarm on it.
```

### Why it looks like this

Two constraints pull in opposite directions: **LINE requires HTTP 200 within 2
seconds**, and **an agent turn takes seconds to minutes**. Everything between the
queues exists to reconcile that.

| Decision | Reason |
|---|---|
| CloudFront in front | Stable custom hostname (LINE's webhook URL is painful to rotate), one place to attach a WAF, Shield Standard, TLS terminated near LINE's egress |
| HTTP API origin, not a Lambda function URL with OAC | OAC signs with SigV4 and **requires the caller** to send `x-amz-content-sha256` for POST bodies. LINE never will, so OAC cannot work here |
| FIFO queues | `MessageGroupId` = one conversation, so turns never run concurrently or out of order. `MessageDeduplicationId` = LINE's `webhookEventId`, which absorbs LINE's at-least-once redelivery for free |
| A router **between** two queues | Dropping an `unfollow`, a sticker, an unauthorised user or an over-quota conversation costs milliseconds of a 512 MB Lambda. Making the agent decide costs a container cold start plus a model call |
| All replies via IntakeFn | One component owns the channel in both directions, so the token lives in one place — and the component running LLM-authored `bash` holds no channel credential at all |
| Container Lambda for the agent | pi is an npm CLI needing `git`/`ripgrep` on PATH; and Lambda's per-execution Firecracker microVM *is* the sandbox, so the isolation boundary is AWS's rather than ours |
| `maxConcurrency` on the agent event source | The only real brake on runaway model spend |

---

## Three things that are config, not code

| Concern | Lives in | Change without a deploy? |
|---|---|---|
| Which chat platform | `src/shared/mappings/*.json` | Yes — inline override in the bot-config row |
| Which model + search backend | `src/agent/config/providers.json` | No (baked in the image), but per-channel *selection* is a DynamoDB edit |
| Which channel, who may use it, quota | Bot-config DynamoDB table | Yes |

### Webhook mapping

The inbound shape is declarative. `line` is the default:

```jsonc
{
  "id": "line",
  "signature": { "header": "x-line-signature", "algorithm": "sha256", "encoding": "base64" },
  "eventsPath": "events",
  "channelIdPath": "destination",
  "emptyEventsIsChallenge": true,           // LINE's "Verify" button posts events: []
  "fields": {
    "type": "type",
    "id": "webhookEventId",
    "messageType": "message.type",
    "text": "message.text",
    "replyToken": "replyToken",
    "userId": "source.userId",
    "conversationId": ["source.groupId", "source.roomId", "source.userId"],
    "redelivery": "deliveryContext.isRedelivery"
  },
  "accept": { "eventTypes": ["message", "postback"], "messageTypes": ["text"] },
  "unsupportedReply": "I can only read text messages right now."
}
```

Paths are read by a small pure evaluator (`src/shared/path.ts`) — no `eval`, so an
operator-supplied mapping can never become code execution. `generic-hmac.json` is
shipped alongside to keep the DSL honest (GitHub-style hex signature, single event
per request, command prefix).

**Limitation, stated plainly:** the signature check covers the raw body only.
Schemes that sign more than that — Slack signs `v0:{timestamp}:{body}` — need a
change in `src/shared/signature.ts`, not just a mapping.

Outbound stays in TypeScript (`src/shared/channel/line.ts`) because the hard parts
there are behavioural — reply-token expiry, the 5-message cap, the 5000-character
cap, rate limits — which a template DSL expresses badly.

### Provider profiles

Reasoning model and web-search backend are **independent axes**:

| Profile | Model | Search | Leaves AWS? | Needs an API key? |
|---|---|---|---|---|
| `bedrock` | Claude on Bedrock | none | no | no |
| `bedrock-websearch` **(recommended)** | Claude on Bedrock | AgentCore Gateway `WebSearch` | no | no |
| `bedrock-mantle-websearch` | Claude on Bedrock | Bedrock built-in `web_search` | no | yes (Bedrock API key) |
| `openai-websearch` | GPT on OpenAI | OpenAI Responses `web_search` | yes | yes |
| `bedrock-exa` | Claude on Bedrock | Exa | queries only | yes |
| `readonly-triage` | Claude on Bedrock | none | no | no |

Notes on the two AWS-native search paths:

- **AgentCore Gateway WebSearch** — model-agnostic, MCP `tools/call`, SigV4 with the
  execution role (so no key), Amazon's own index plus a knowledge graph, queries
  never leave AWS. Needs a gateway with a `web-search` connector target; pass its
  URL/ARN as context. Regions: `us-east-1`, `eu-west-1`, `ap-northeast-1`.
- **Bedrock built-in `web_search`** — served on the `bedrock-mantle` Responses
  endpoint, so the *search call* runs on an OpenAI GPT model. That does **not**
  constrain the agent's reasoning model, because search is a separate request.
  Regions: `us-east-1`, `us-east-2`, `us-west-2`, `us-gov-west-1`.
  `external_web_access` is set explicitly to `false`; omitting it leaves the API
  default of `true`, and every Fetch then fails authorization before the cache is
  read, silently degrading results behind a 200. The stack deliberately does **not**
  grant `bedrock-websearch:ExternalWebAccess`.

The search tool is only copied into pi's directory when the active profile enables
it, so `backend: "none"` means the capability is *absent*, not merely unused.

### Bot config item

One item per channel in the bot-config table (`destination` = the bot's own user id,
present in every LINE webhook):

```json
{
  "destination": "U1234567890abcdef",
  "channelSecretArn": "arn:aws:secretsmanager:...:secret:line-secret-AbCdEf",
  "channelAccessTokenArn": "arn:aws:secretsmanager:...:secret:line-token-AbCdEf",
  "profile": "bedrock-websearch",
  "mapping": "line",
  "systemPrompt": "You support the payments platform. Prefer read-only AWS calls.",
  "allowedUserIds": ["Uaaa...", "Ubbb..."],
  "hourlyQuota": 30,
  "enabled": true
}
```

> **Set `allowedUserIds` before pointing this at a real channel.** Omitting it means
> anyone who can message the bot can drive an agent that holds `bash` and your
> execution role. The default is open so a lab deployment works out of the box.

`mappingOverride` (an inline mapping object) onboards a new platform with no deploy.
`hourlyQuota: 0` disables the agent for a channel while leaving the webhook up.

---

## Deploy

```bash
npm install

# 1. Store the LINE credentials.
aws secretsmanager create-secret --name chatops/line-channel-secret       --secret-string '<channel secret>'
aws secretsmanager create-secret --name chatops/line-channel-access-token --secret-string '<long-lived token>'

# 2. Deploy. Secrets are referenced by ARN; nothing sensitive goes in context.
npx cdk deploy -c chatops='{
  "defaultChannel": {
    "channelSecretArn": "arn:aws:secretsmanager:...:secret:chatops/line-channel-secret-AbCdEf",
    "channelAccessTokenArn": "arn:aws:secretsmanager:...:secret:chatops/line-channel-access-token-AbCdEf",
    "profile": "bedrock"
  },
  "agent": { "maxConcurrency": 5, "bedrockModelIds": ["anthropic.claude-sonnet-5*"] }
}'
```

Then paste the `WebhookUrl` output into **LINE Developers → Messaging API → Webhook
URL**, press **Verify** (the empty-`events` ping is answered as a challenge), and
turn **Use webhook** on.

Optional context keys: `searchGatewayUrl` / `searchGatewayArn` (AgentCore WebSearch),
`edge.domainName` + `edge.certificateArn` (custom domain; the cert must be in
**us-east-1**), `edge.wafWebAclArn` (a `CLOUDFRONT`-scoped web ACL, so also
us-east-1), `edge.originVerifyHeaderValue`, `providerSecrets.*`.

### Verify the model ids first

`providers.json` names `global.anthropic.claude-sonnet-5`. Confirm what your account
and region actually have before deploying:

```bash
aws bedrock list-inference-profiles
aws bedrock list-foundation-models --by-output-modality TEXT
```

---

## Development

```bash
npm run build     # type-check
npm test          # 27 tests: pure logic + stack assertions, no AWS, no network
npx cdk synth     # full template
npx cdk diff
```

`test/mapping.test.ts` needs neither AWS nor network — that is the payoff of keeping
signature verification, normalisation and the filter as pure functions returning
`Result` instead of throwing. Effects live only at the handler boundaries.

### Layout

```
bin/                          CDK app entry; config comes from cdk context
lib/
  config.ts                   deploy-time config types
  chatops-microvm-stack.ts    composition (thin)
  webhook-edge.ts             CloudFront + HTTP API + IntakeFn (both directions)
  queues.ts                   FIFO queue + DLQ factory
  router.ts                   RouterFn
  agent-runtime.ts            container Lambda + scoped IAM
  state.ts                    DynamoDB tables (bot config, conversation state)
src/
  shared/                     used by all three functions (copied into the image)
    fp.ts                     Result, memoizeAsync, chunkText
    path.ts                   pure field-path reader (the mapping evaluator)
    mapping.ts                mapping types, normalisation, the filter
    mappings/*.json           line (default), generic-hmac
    signature.ts              HMAC verification
    channel/line.ts           outbound LINE, on @line/bot-sdk
    botConfig.ts              DynamoDB lookup + cached secret reads
    quota.ts                  atomic conditional hourly counter
    outbox.ts                 publish to the response queue
    job.ts                    queue envelopes + FIFO group key
  ingest/                     index.ts dispatches: HTTP → webhook.ts, SQS → outbound.ts
  router/                     the filter stage
  agent/                      separate package, own tsconfig, own Dockerfile
    config/providers.json     provider profiles
    src/{index,pi,providers,workspace}.ts
    pi/extensions/websearch/  pi extension: web_search over 4 backends
```

Libraries are deliberately not hand-rolled: `@line/bot-sdk` for LINE (vendor's own
`validateSignature` and typed message models), and Powertools for AWS Lambda for
secret caching (`parameters`), structured logs (`logger`), and — the one that most
earns its place — `batch`'s `SqsFifoPartialProcessorAsync`, which on failure fails
the rest of *that message group* while letting other conversations complete.

---

## Security posture

- **HMAC over the raw body**, compared with `timingSafeEqual`. The channel id is read
  from an unverified body to pick the secret — safe, because choosing a different id
  only changes which secret the forgery is checked against.
- **The agent holds no channel credential.** Replies go through the response queue,
  so a prompt injection that fully owns the agent process still cannot speak as the
  bot account.
- **Scoped Bedrock IAM**, not `Resource: "*"` — this role is handed to a model any
  user of the channel can prompt.
- **`bedrock-websearch:ExternalWebAccess` is not granted**, closing the documented
  exfiltration path where an agent encodes data into a URL it then asks to fetch.
- **Tool allowlist per profile.** `readonly-triage` drops `bash`/`write`/`edit`
  simply by shortening the list.
- **Every tool call is logged** with 3-month retention. An agent with `bash` against
  an AWS account needs an audit trail.
- Non-2xx responses are reserved for genuinely unauthenticated requests: a
  misconfigured channel gets a 200-with-ignored, because LINE disables a webhook that
  keeps failing.

### Not yet verified

The agent container image has **not been built** — no Docker in the authoring
environment. Type-checking and esbuild bundling of the handler both pass, but the
`Dockerfile` steps (pi install, `dnf` package names, `pi --list-models` warm-up) and
the pi CLI flags are unexercised. Build it before you trust it:

```bash
docker build -f src/agent/Dockerfile -t chatops-agent src/
```

Also unexercised end to end: the AgentCore Gateway SigV4 call (signing service name
`bedrock-agentcore`) and pi's Bedrock credential pickup from Lambda's ambient
`AWS_SESSION_TOKEN`. If the latter fails, switch the profile's credentials to a
Bedrock API key secret — the `bedrock-mantle-websearch` profile shows that shape.

### Not implemented

**Conversation memory.** Each turn starts a fresh pi session in a fresh `/tmp`, so
the agent has no recollection of previous messages. Adding it means persisting pi's
session JSONL (S3, keyed by conversation) and restoring it before the run — the
`conversationId` partition in the conversation table is where the pointer belongs.
It was left out rather than half-built.
