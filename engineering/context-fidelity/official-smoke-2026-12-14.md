# Official DeepSeek preview smoke · 2026-12-14

Authorized upper limit: three generation requests. Source revisions tested:
Agent `f8aac0c4f401e17e6343edadf09cd8434e980816` and Gateway
`25487ff2498b2b265a83d50b45e4fa42706ceed4`. Subsequent companion changes are
test-fixture coverage, a CI pin and this evidence, not production behavior.

The root Agent executed a temporary two-step echo task through local HTTP
Gateway and the official DeepSeek Chat endpoint, selecting the exact model
ID `deepseek-flash` from the official catalog. Only the echo tool was exposed.
The two participants were configured for negotiated preview replay; no prod
deployment, no real tool side effects, no production history. The verifier
checked independent committed receipts for A and B and terminal status;
neither model self-report nor Todo marked the task complete.

| Request | Official HTTP / terminal | Reasoning received | Prior explicit empty fields | Prior native call/result pairs |
|---|---|---|---:|---:|
| 1 | 200 / tool_calls | Present, nonempty | 0 | 0 |
| 2 | 200 / tool_calls | Present, exact empty string | 0 | 1 |
| 3 | 200 / stop | Present, exact empty string | 1 | 2 |

The official API accepted the third request with the empty field preserved
rather than synthesized, and the Agent run completed with both receipts.
Exactly 3 generation calls, 2,577 total tokens reported (2,435 input and
142 completion). No credentials, raw reasoning, native IDs, or response bodies
are included in this evidence.

This is one successful bounded real task, not an estimate of premature-stop
rates, cache improvement, arbitrary in-flight recovery, native compaction,
or behavior on other models/relays. Local streaming/nonstreaming tests cover
also absent and null fields, which must not become invented empty state.
