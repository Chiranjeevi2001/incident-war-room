# PayLoom: performance, UI and report handoff

## Request for the next chat

Work in `incident-war-room` on the existing `testing` branch. Diagnose and improve investigation latency and UI responsiveness, and replace the current print-style output with an enterprise-quality, downloadable incident PDF. Preserve existing data. Use isolated application/checkpoint schemas and a read-only evidence snapshot for tests. Never put credentials or the evaluation answer key into prompts. Measure before and after, keep the existing flows working, and report actual results and remaining limitations.

The user's prototype is at `../PayLoom prototype/PayLoom.html`; it is a visual and interaction reference, not a live implementation. The user was unhappy with both the earlier UI and the current sparse PDF. Keep the prototype's design language while improving the actual wired application.

## Current workspace and running session

- Repository: `/Users/mpraaj/Downloads/Oracle-hackathon-Projects-03Nov-main/incident-war-room`.
- Branch at handoff: `testing`, based on commit `0dafb57` (`Testing scenarios`). There are substantial **uncommitted changes**, including untracked prototype CSS and font-license files. Run `git status --short --branch` and inspect the diff before editing. Do not reset, stash, switch branches, or discard anything without understanding it. Local `main` and `develop` must remain.
- The user is testing the updated app at `http://127.0.0.1:18768/`. At the time of this handoff an investigation and a follow-up existed there, and the follow-up was still running.
- This is a temporary local test server using an isolated application/checkpoint schema, a read-only evaluation evidence snapshot, and a private copy of the runbook catalog. It was launched by `/private/tmp/payloom_manual_ui_refresh.py`, which reads local configuration privately. **Do not print environment variables or credentials. Do not stop or restart this server, its runner, or drop its temporary schema while the user needs that chat:** the runner's cleanup drops its schema. Use another temporary schema and port for benchmarks. Temporary files and running processes may not persist across sessions or machines.
- Older isolated test servers were left on ports `18764` and `18766` to preserve their test sessions. They are older backend processes, even though static UI assets may have been rebuilt. Do not assume a screenshot or URL refers to the latest code without checking the port and server startup time.
- `Agents/.env`, wallets, the OCI config and `/private/tmp/payloom-evaluation-15dpxqep/evaluation.env` are private. The user runs an OCI session refresh script. The current uncommitted `ReloadingSecurityTokenSigner` in `Agents/runtime.py` reloads the token file for new requests; an actual OCI validation call was verified with one client across an invalid-to-refreshed token change. Do not echo token values.
- Generated `evaluation/results/` and `UI/dist/` are Git-ignored. Build the UI after source changes. The source snapshot and checkpoints are not a substitute for a backup; preserve them.

## Measurements already taken

These are observations from a small read-only probe against the user's local isolated server on 16 December 2026, around 16:04 UTC (21:34 IST), while another turn was active. They are not a controlled benchmark, percentiles, or production targets. No question, evidence, credential or answer-key content was printed by the probe.

| Measurement | Observed |
| --- | --- |
| Local `/health` | 3 ms, 2 ms |
| `GET /api/v1/investigations` | 1,195 ms, 940 ms |
| `GET /api/v1/investigations/{id}` | 947 ms, 1,153 ms |
| `GET /api/v1/investigations/{id}/turns` | 6,780 ms, 5,956 ms |
| `GET /api/v1/investigations/{id}/evidence?limit=100` | 4,155 ms, 929 ms |
| Earlier separate read-only sample | Session list 1,000 ms; turn list 3,973 ms |
| Completed first turn | 796 s from stored `created_at` to `updated_at` (13 min 16 s) |
| Follow-up at probe time | `investigating`, stage `analyst`, ~228 s since turn creation |

A later read-only status check found the follow-up still investigating at approximately 367 seconds since creation. The 796-second span **includes waiting for human clarification/reviews and persistence**, and cannot be described as pure model latency. `updated_at` is changed by multiple lifecycle actions; the active turn's stored created-to-updated span was only 8 s and does not measure its eventual duration. Do not sum these numbers or infer p95 from two samples. Re-measure the user-perceived elapsed time from submit through first meaningful result, each pause/resume, final report, and the user-excluded automated portions.

The active server's log contained five structured-output validation failures across its lifetime, but zero node elapsed-time or successful agent duration records. Both node and agent success timings are currently logged at INFO and may be filtered by the server's logging configuration. The log also includes access entries. It is temporary and its contents can include identifiers; treat it as private. Do not infer the full time breakdown from those five warnings.

## Likely bottlenecks to validate

These are hypotheses from source inspection and the measurements, not confirmed root causes:

1. **Synchronous progress writes on the event loop.** `Agents/graph.py` wraps nodes with `instrument_node` and invokes `on_progress` synchronously. `API/app.py`'s `progress()` calls both `store.set_progress()` and `store.append_event()` synchronously. Each uses Oracle access/commit; event insertion also takes a row lock and computes the next event ID. This happens for starts, completions and pauses. Measure time and event-loop stalls before changing it. Any async batching or moving work to a thread must preserve event ordering, lifecycle state, worker exclusivity, audit and crash recovery.
2. **Read amplification and pool contention.** `UI/src/V1.tsx` refreshes investigation detail, all turns, and an evidence page together on progress/status updates. Session list is also fetched on startup and after submissions. Each can trigger Oracle calls and CLOB/JSON decoding. The UI now coalesces overlapping streamed updates, but still re-fetches multiple resources. The SSE loop in `API/app.py` calls `events_after` roughly every second; the API and worker share a synchronous Oracle pool with `max=4` (`Agents/runtime.py`), while a separate async pool is used for checkpoints. Measure connection acquisition, database query and serialization time separately. Parallel UI reads, polling, checkpointing, the worker, and another browser may compete.
3. **Button completion waits for a refresh.** The UI `submit()` awaits a follow-up `refresh()` even after a successful POST. Source lookup waits for the source endpoint, which re-resolves evidence and runs guardrails. Measure click-to-paint, POST acceptance, follow-up reads, React render time and whether the button is disabled longer than needed. Preserve idempotency and avoid falsely displaying an action as accepted before the server confirms it.
4. **Repeated cloud calls and retries.** The graph uses commander, analyst, skeptic, runbook and scribe as needed. The agent adapter `Agents/oci_agents.py` retries malformed JSON up to twice, retries selected transient service errors with backoff, and may create/delete a session when an endpoint requires it. OCI has repeatedly produced malformed initial analyst/skeptic output; at least one HTTP 400 was also observed. Guardrail checks occur at multiple trust boundaries, and timeline evidence is checked in batches. Measure each role/attempt, retry, session creation/deletion, guardrail, and OCI/network duration. Do not remove safety checks or weaken evidence/citation validation to reduce latency.
5. **Retrieval and ranking.** `Agents/oracle_evidence.py`, `Agents/processing.py` and `RAG/retrieval/oracle.py` perform embedding, scoped vector/lexical search, event resolution, trace expansion and reranking. Ranking may make separate calls for general groups, changes, exact event hints and failover context. `RAG/retrieval/pipeline.py` has a timings dictionary for its standalone retrieval path, but V1's `search_chunks`/graph path does not necessarily expose that breakdown. Measure actual V1 stages before assuming those timings cover the user's chat.
6. **Serial work and rendering.** `API/app.py`'s single queue worker drains records serially. `UI/src/V1.tsx` renders turn and evidence arrays in one component; large timelines and repeated refreshes may cause work on the main thread. Profile with actual data before adding memoization/virtualization; preserve citations, accessible keyboard controls, mobile layout and review state.

Use a monotonic clock for durations and correlate a privacy-safe request/turn identifier with queue, validation, retrieval, model calls, persistence, SSE receipt and browser paint. Record counts, statuses, sizes and error categories—not raw questions, log text, credentials, prompts, answer keys or full service error messages. Use browser Network and Performance tools to measure click-to-response, long tasks, frame drops, request waterfalls, duplicate fetches and layout/repaint. Separate UI responsiveness from cloud and Oracle time. Include cold/warm runs and p50/p95 only with an adequate sample, and state environment, concurrency, retry counts and any user wait separately.

## Current UI and PDF implementation

- UI entry: `UI/src/V1.tsx`, built by `UI/build.mjs` to `UI/dist/v1.js` and `v1.css`, served by `API/app.py`. `UI/v1.html` is the shell. `UI/src/prototype.css` was extracted from the supplied prototype, `UI/src/prototype-live.css` has integration overrides, and `UI/PROTOTYPE_FONT_LICENSES.txt` retains the supplied license notices. React uses live `/api/v1` data; it does not run the prototype's scripted answers. The legacy local app under `UI/src/App.tsx` / `API.local_chat` is separate.
- Current UI features include saved chats, optional time/service scope, streaming status, follow-ups, all six review action types, high-risk confirmation, timeline/trace/log views, paginated source records, source dialogs, dark mode, search and report dialog. The current running server was started before any future source changes; backend changes require a restart in a **different isolated schema** or after explicit safe migration of the user's session.
- Current PDF is **not a purpose-built enterprise report**. The Report dialog in `UI/src/V1.tsx` renders report text plus citation buttons, then calls `window.print()`. Print CSS in `UI/src/prototype-live.css` hides the workspace, prints a plain ordered list of event hashes and relies on the browser's print/save-as-PDF dialog. The user's screenshot shows a mostly blank page, plain text, raw hashes, and browser URL/header. It does not assemble the whole investigation into a designed report.
- Design a real report from available server-backed data: title and status, question and scope, executive summary, precise finding vs hypothesis, evidence timeline, understandable citations with original source/line/time, measured impact only when supported, uncertainties and search limits, recommended runbook and the actual human decision, follow-up outcomes, and report/version/generated time where available. Clearly distinguish proposed actions, approved decisions and executed actions; never claim remediation executed. Avoid invented data or baselines. Produce consistent typography, sensible pagination, page numbers, safe long-text wrapping, readable tables, accessible color/contrast and a usable file name. Preserve source references without forcing readers to decode raw hashes. Suppress browser-generated headers where possible; use an actual repeatable PDF rendering strategy if needed. Validate extracted PDF text, links/citations, multiple pages, missing evidence, long values, mobile/desktop, and redaction. Do not embed real credentials or private unredacted logs.
- Match the supplied prototype's polished visual language while using live data. No fake data, scripted demo answers, simulated model selection, or hard-coded incident claims in the live UI.

## Data quality and safety constraints

- The last full ten-case golden run after the current retrieval changes completed seven ordinary cases; all three guardrail prompts were rejected as intended. Citation ID validity was 100% in completed cases, but ID membership is not semantic claim validation. P1/P2/P4 passed the root-cause keyword screen; P3 did not because its count answer does not state the failover cause. P3's event-level recall after ranking was 3.68%; separate inspection found all five expected event types represented after the failover/dependency change. Q1 event-level recall remained low. These are limits of the current evidence and metric, not proof of readiness.
- A P3 scoped aggregate returned 312 with example citations in the isolated evaluation snapshot. Do not infer a whole-population count from samples. P4 includes the observed traffic rise but labels its causal relationship unverified. P1 includes the preceding configuration change with causal uncertainty. Do not promote temporal correlation to established causation.
- Oracle recovery matrix and concurrent submission tests passed in temporary schemas; ambiguous or legacy checkpoint cases deliberately require operator review. Do not blindly replay decisions, alter checkpoints, or claim automatic recovery for ambiguous writes.
- Synthetic marker checks previously passed for isolated Oracle event/chunk storage, retrieved groups and the agent timeline payload; not every user-input, checkpoint and model-facing surface has been exhaustively audited. Current local input checks reject credential-shaped values before persistence/guardrail calls in covered paths. Continue security evaluation without sending real secrets or answer-key data to any model.

## Suggested next steps

1. Check the active chat status with read-only calls and agree on a reproducible isolated workload. Don't stop the user's test session. Capture a fresh baseline including complete automated portions and explicit human-wait intervals.
2. Add safe, correlated timings at the browser, API, queue, Oracle acquisition/query/commit, checkpoint, guardrail, retrieval, agent role/attempt, and SSE/render boundaries. Check the logger setup: the current live process did not emit node/agent INFO timing lines. Measure a few runs before choosing what to optimize.
3. Fix the largest measured bottlenecks one at a time. Pay special attention to event-loop blocking, duplicated remote checks, full snapshot reads, SSE polling/refresh storms and button busy state; use coalescing/caching/batching only when consistency, scope, authorization and crash-boundary semantics remain correct.
4. Implement the report from actual investigation data with a dedicated accessible print/PDF layout or renderer, then inspect the real PDF visually and extract its text/source references. Do not present the current print page as a finished enterprise report.
5. Run the full regression suite, deterministic browser tests (including mobile, dark mode, reviews, source pagination, follow-ups, error handling and PDF), isolated Oracle recovery/concurrency/security checks, live OCI workflow and complete golden evaluation. Compare measured performance and factual/citation quality with the baseline. Keep the user informed and report failures honestly.

## Useful checks

Run from the repository root:

```sh
git status --short --branch
git diff --check
PYTHONPATH=.:syntheticDataGenerator .venv/bin/python -m pytest --import-mode=importlib API Agents Application Integrations RAG/retrieval RAG/ingestion/pilot syntheticDataGenerator/tests -q
cd UI
npm run build
npm test
npm run test:browser
```

Browser automation starts a local loopback server and may need the appropriate sandbox network permission. Live test files include `UI/browser/live.cjs` and `UI/browser/insufficient-live.cjs`; they need a deliberately configured isolated server and OCI session. The latest recorded full Python run before this handoff was 255 passed, 8 skipped and 1,425 passing subtests; a later focused runtime/API run passed 42 tests. The latest UI build, seven UI unit tests and the prototype browser regression passed. The live prototype browser tests passed payment/review/source/reload/ledger follow-up and insufficient-evidence/source/reload/follow-up flows in schemas that were subsequently removed. These checks do not establish a latency target or complete semantic/security acceptance.

The adaptive LLM tools requested in the supplied `AGENTS.md` instructions were not available in the prior session. Recheck available tools in the new session and follow the instructions if they are available; never send credentials.
