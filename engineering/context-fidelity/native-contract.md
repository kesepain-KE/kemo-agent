# S2 · Kemo 2.0 additive DeepSeek Chat preview contract

Orthogonal to task completion; preserve current typed items and canonical call IDs. Do not add strict item fields or replace the published 2.0 vendor artifact. Feature key: `kemo_context_fidelity`; wire object version 1. Unsupported base versions can parse but may ignore extensions, so do not enable replay unless explicitly opted in. Only DeepSeek Chat with an explicit route profile and reasoning enabled. No claim of signed/opaque/OpenAI/Anthropic exact replay in this slice.

- Request `extensions.kemo_context_fidelity`: `{"version":1,"turns":[]}` enables handshake or new chain; when sending turns, the response scope from the prior handshake is mandatory (`scope` string). Each turn maps canonical projected item IDs in the very same request: `{"reasoning_item_id":"rs_…","message_item_id":"msg_…","tool_ids":{"callid_…":"arbitrary-exact-native-id"}}`. `message_item_id` may be omitted for tool-only turn; tool_ids may be empty for a no-tool assistant turn. The scope is an opaque local route/credential-generation token. No provider reasoning in extension; typed ReasoningItem.content is preserved. Explicit empty is represented separately as noted below; never synthesize text for absent reasoning.
- Response `extensions.kemo_context_fidelity`: `{"version":1,"scope":"…","turns":[turn]}` using its own typed output item IDs and canonical call IDs. Only emit for accepted terminal responses on opted-in routes; no extension on incomplete or invalid tools. Agent must require verified matching handshake before sending prior native data, reject mismatch without executing tools or claiming success. Route credential failover fails closed. A selected deployment/identity—not a free-form model name—binds scope. Never echo raw auth or logging payload.
- Native request projection joins a reasoning item, optional message and ordered calls into one native assistant message; results pair in call order with exact native IDs. Keep raw argument string when it agrees with typed arguments. Unknown/malformed envelope, unknown refs, duplicate/cross-turn refs or state, missing required reasoning/result: explicit error. Any broader bypass is restricted to legacy mode only. Treat signed/exact-prefix and compaction modes as unsupported until independently proven.
- User-defined data/anchors remain in the existing stable-history/virtual/dynamic-tail ordering. Do not mutate existing RAW or advertise native routes outside the tested envelope. Deterministic diagnostics report categories/counts only. No new Todo or provider retry.

## Implemented preview boundary

Main conversation runtime opts in with `provider.kemo_context_fidelity: true`
on a fresh conversation and a supported native reasoning route. Direct Chat
requires the trusted DeepSeek route configuration; relay requires the paired
Gateway and negotiated profile. See [Gateway PR](https://github.com/kesepain-KE/kemo-adapter-api/pull/2).

A missing accepted envelope, untrusted route, foreign scope, partial tool
receipts or required compaction fails explicitly; accepted tool side effects
are not replayed. Already-sent tails remain at the same wire boundary. The
normal CardStream prefix, memory and Todo defaults remain unchanged.

Disable native replay and start a new legacy run to roll back behavior.
For binary rollback to software that cannot read CardStream schema v9,
restore the pre-migration backup while the instance is stopped, preserving
a separate copy of the current history first. Databases are not downgraded
in place. No production deployment or migration was performed for this patch.

### No-reasoning terminal versus missing continuation

A valid visible `stop` without links to tools may be a terminal answer even if
the relay omits reasoning. It carries an empty replay-turn list; if further
work is required, attempting to replay that unmapped assistant history fails
closed. By contrast, a thinking response that asks to execute tools without
required reasoning is rejected before any tool is dispatched. The integrated
synthetic fixture now exercises a final answer without reasoning separately
from tool-turn replay.

## Follow-up: explicit empty and private durable reasoning cards

`reasoning_empty: true` is an alternative to `reasoning_item_id`, anchored by
the assistant message or first mapped tool. It encodes only an exact empty
string that was actually present. Missing or null with a tool proposal still
blocks it. An empty turn never pretends to be a ReasoningItem.

CardStream schema v9 adds a private durable card table for typed reasoning
batches and associated response identity and exact native tool IDs, plus a
checkpoint for committed dynamic tail lineage. Existing RAW records are
unchanged; old text is not imported as native. The private row and model ACK
commit in the same transaction, ranges are bounded and payload digests are
verified. Replay still requires real CardStream terminal tool receipts. The
normal CardStream text, history search, UI and streaming reasoning feeds do
not contain the authoritative native body for opted-in runs. Private rows are
local SQLite data, not a separate encrypted vault; backups must be treated
as private. Logical deletion or generation change purges the corresponding
private rows.

The existing safe owner-claim path for a lost user-decision wait can now
load its committed native batches across a restart. Under the same
credential/route/model/session and policy, direct scope is stable; the
paired Gateway also requires its existing vault and unchanged catalog and
caller. Uncertain external tool execution remains non-replayable. Ordinary
restart of arbitrary in-flight work, legacy/native migration of old reasoning,
external-agent replay, provider-native compaction, signed alternate routes
and statistical model benchmarks are not claimed. The runtime keeps the
current task and guidance in their existing historical positions and fails
before compaction if the active strict chain cannot fit.
