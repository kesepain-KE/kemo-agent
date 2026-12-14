# S2 · Kemo 2.0 additive DeepSeek Chat preview contract

Orthogonal to task completion; preserve current typed items and canonical call IDs. Do not add strict item fields or replace the published 2.0 vendor artifact. Feature key: `kemo_context_fidelity`; wire object version 1. Unsupported base versions can parse but may ignore extensions, so do not enable replay unless explicitly opted in. Only DeepSeek Chat with an explicit route profile and reasoning enabled. No claim of signed/opaque/OpenAI/Anthropic exact replay in this slice.

- Request `extensions.kemo_context_fidelity`: `{"version":1,"turns":[]}` enables handshake or new chain; when sending turns, the response scope from the prior handshake is mandatory (`scope` string). Each turn maps canonical projected item IDs in the very same request: `{"reasoning_item_id":"rs_…","message_item_id":"msg_…","tool_ids":{"callid_…":"arbitrary-exact-native-id"}}`. `message_item_id` may be omitted for tool-only turn; tool_ids may be empty for a no-tool assistant turn. The scope is an opaque local route/credential-generation token. No provider reasoning in extension; typed ReasoningItem.content is preserved (empty must be explicitly rejected/diagnosed if unsupported, never invented).
- Response `extensions.kemo_context_fidelity`: `{"version":1,"scope":"…","turns":[turn]}` using its own typed output item IDs and canonical call IDs. Only emit for accepted terminal responses on opted-in routes; no extension on incomplete or invalid tools. Agent must require verified matching handshake before sending prior native data, reject mismatch without executing tools or claiming success. Route credential failover fails closed. A selected deployment/identity—not a free-form model name—binds scope. Never echo raw auth or logging payload.
- Native request projection joins a reasoning item, optional message and ordered calls into one native assistant message; results pair in call order with exact native IDs. Keep raw argument string when it agrees with typed arguments. Unknown/malformed envelope, unknown refs, duplicate/cross-turn refs or state, missing required reasoning/result: explicit error. Any broader bypass is restricted to legacy mode only. Treat signed/exact-prefix and compaction modes as unsupported until independently proven.
- User-defined data/anchors remain in the existing stable-history/virtual/dynamic-tail ordering. Do not mutate RAW, claim a DB migration, or advertise end-to-end capability when preview slices remain disconnected. Deterministic diagnostics report categories/counts only. No new Todo or provider retry.

## Implemented preview boundary

Main conversation runtime opts in with `provider.kemo_context_fidelity: true`
on a fresh conversation and a supported native reasoning route. Direct Chat
requires the trusted DeepSeek route configuration; relay requires the paired
Gateway and negotiated profile. See [Gateway PR](https://github.com/kesepain-KE/kemo-adapter-api/pull/2).

The accepted native batch lives in process memory, not a new RAW kind. A
missing prior envelope, untrusted route, foreign scope, partial tool receipts,
interrupted/restarted native run or required compaction causes an explicit
failure; no replay of accepted tool side effects is attempted. The active
preview pins the system/tools and retains each already-sent dynamic tail at
its original boundary. It fails closed rather than compacting an active
native chain. Pre-existing CardStream, memory, and Todo defaults remain
unchanged. Display and persisted legacy thinking policy are not claimed as
fully redesigned. Persistent Reasoning Cards, migration, and native context
compaction are **not** implemented in this preview.

Rollback: turn off the flag in the isolated runner and start a fresh run.
Do not attempt to resume the previous native chain in legacy mode; no storage
migration or production deployment is required for enabling the preview.

### No-reasoning terminal versus missing continuation

A valid visible `stop` without links to tools may be a terminal answer even if
the relay omits reasoning. It carries an empty replay-turn list; if further
work is required, attempting to replay that unmapped assistant history fails
closed. By contrast, a thinking response that asks to execute tools without
required reasoning is rejected before any tool is dispatched. The integrated
synthetic fixture now exercises a final answer without reasoning separately
from tool-turn replay.
