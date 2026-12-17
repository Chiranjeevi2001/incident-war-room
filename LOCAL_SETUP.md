# PayLoom local V1 workspace

Run commands from the `incident-war-room` directory. Keep `Agents/.env`, wallets, and OCI configuration private. The evidence database should be read-only; use a dedicated application and checkpoint schema for tests that create or destroy records. Startup creates missing application and checkpoint tables and backfills initial turn records, so do not point test runs at a schema containing data you do not intend to modify.

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install -r Agents/requirements.txt -r RAG/retrieval/requirements.txt -r RAG/ingestion/pilot/requirements.txt pytest httpx
cd UI
npm ci --registry=https://artifactory.oci.oraclecorp.com/api/npm/global-dev-npm/ --replace-registry-host=always
npm test
npm run build
npm run test:browser
cd ..
```

The browser test uses installed Google Chrome on macOS by default; set `PAYLOOM_CHROME` to another Chrome or Chromium executable if needed.

Load the existing environment file into the server process and bind to loopback:

```sh
.venv/bin/python -c 'from dotenv import load_dotenv; import uvicorn; load_dotenv("Agents/.env", interpolate=False); uvicorn.run("API.app:app", host="127.0.0.1", port=8000)'
```

Open `http://127.0.0.1:8000/`. The legacy SQLite demo remains available through its separate `API.local_chat` entry point; see `UI/README.md` for its commands.

## Check LangSmith monitoring

Set `LANGSMITH_API_KEY` and `LANGSMITH_AGENT_ID` in the private `Agents/.env` already loaded by V1. Use `LANGSMITH_AGENT_ENVIRONMENT=local` for the local tracing environment. If the key can access multiple workspaces, set `LANGSMITH_WORKSPACE_ID` to the target workspace. Set `LANGSMITH_ENDPOINT` when using a regional endpoint. The key needs permission to read the agent and runs and to submit traces.

Run `npm run build` from `UI/`, restart the V1 backend, and open **Monitoring** in the top bar. Start an investigation in the browser or through the existing PayLoom MCP, wait for a result or a review prompt, and use **Refresh** to see its run. Select the run to see its stage timings or choose **Failures only**. The panel lists up to 24 recent execution segments in the selected time range. Resuming a paused investigation creates another segment, so time spent waiting for your reply is excluded. New telemetry includes stage names, durations, and outcome labels. Prompts, source records, report text, raw exceptions, and the API key stay out of the trace payload and dashboard response.

## Use PayLoom from Codex

With V1 running, install and register the optional stdio adapter from `incident-war-room`:

```sh
.venv/bin/python -m pip install -r API/requirements-mcp.txt
codex mcp add payloom -- "$PWD/.venv/bin/python" "$PWD/API/payloom_mcp.py"
```

If V1 uses another loopback port, add `--env PAYLOOM_URL=http://127.0.0.1:<port>` before the command separator, replacing `<port>` with your port number. Restart Codex, check that `payloom` is listed, and ask “Use PayLoom MCP to investigate why payments failed around 2 a.m.”

Codex can submit clarifications, review decisions and follow-ups using the same investigation as the browser. Use the link returned in the chat to open its current state in PayLoom on the same machine. To continue in another Codex chat, give it the investigation ID or link. If the other surface already handled a prompt, reload its current state before deciding on the next action.

Codex Code Mode can compose these same MCP tools on supported builds. To try it for one CLI session, launch `codex -c features.code_mode.enabled=true`. For example, ask Codex to compare the statuses of several PayLoom investigation IDs and return a compact summary. The regular investigation workflow uses direct MCP calls by default.

## Verify the local setup

The V1 workspace uses the supplied PayLoom prototype's layout and connects to the investigation API. Saved chats, source details, follow-ups and review decisions come from the configured application schema. The timeline and measurement cards show only records returned by the authorized evidence search. The report dialog can be printed or saved as a PDF using the browser. Rebuild the UI after changing its sources; restart the backend to load Python changes.

For OCI security-token profiles, the backend reads the current token file when signing requests, so an external session refresh can take effect without restarting the backend. If validation reports an authentication failure, check the configured OCI profile and refresh process; the text was not submitted. An unavailable validation service is separate from an investigation finding insufficient evidence.

Run the offline Python suites with the generator package on the import path:

```sh
PYTHONPATH=.:syntheticDataGenerator .venv/bin/python -m pytest --import-mode=importlib API Agents Application Integrations RAG/retrieval RAG/ingestion/pilot syntheticDataGenerator/tests -q
```

Some live and restart tests are opt-in or require additional dependencies. Browser tests use deterministic mock API responses and do not establish live OCI acceptance.

## Recovery

The worker holds a database lock to prevent a second worker using the same application store. On restart, it reconciles a completed decision or a later interrupt when their checkpoint state is unambiguous. A newly persisted resume write can be continued when its fingerprint matches the accepted decision. Cases without checkpoint metadata or with ambiguous writes are marked `recovery_required`. Do not resubmit the old decision or edit checkpoint tables blindly. Preserve the application records and checkpoint data, inspect the original interrupt and pending writes with an operator familiar with the installed Oracle saver, and establish the outcome before any manual intervention. Automatic resolution of all such cases is not yet implemented.

## Verification recorded on 2026-12-16

The Python offline suite passed 233 tests with 8 skips (plus 1,416 passing subtests). The UI unit tests, production build, and deterministic Chrome workflow test passed. An isolated Oracle schema test covered table setup, one-worker locking, turn persistence, idempotent follow-up creation, and atomic decision completion. The opt-in live INC-001 graph pilot passed its four-process clarification, investigation, remediation review, and report approval sequence with an isolated checkpoint schema. Both temporary schemas were removed.

This does not establish the full V1 acceptance criteria. In particular, the live browser workflow, complete crash-boundary matrix and automatic recovery for ambiguous resume writes, broader four-incident READY snapshot, and ten-question golden evaluation have not passed. The deterministic browser test uses mocked API responses.

To build the broader evaluation snapshot, use a dedicated loader schema and follow `RAG/ingestion/pilot/README.md`, adding `--evaluation`. Keep the resulting schema and its credentials isolated. To run the ten-question evaluation against that snapshot, load its configuration privately and run:

```sh
PYTHONPATH=. .venv/bin/python -m evaluation.golden --output evaluation/results/results.json
```

The evaluator sends only the questions and retrieved evidence to models; it loads the reference answer key afterward for scoring. Keyword matches are screening aids, not adjudicated root-cause accuracy. Review guardrail results and source support before treating the evaluation as acceptance.

A later isolated evaluation import published a READY snapshot with 29,792 events, 4,678 chunks, eight services, and five explicitly covered intervals. Its private connection overrides are in `/private/tmp/payloom-evaluation-15dpxqep/evaluation.env`; protect that file as credentials. The existing evidence dataset was not modified. The checked-in `API.test_oracle_recovery` matrix passed in a separate temporary schema for all six pause types, and that schema was removed. A live browser run completed its initial report, opened an original source, restored after reload, and submitted a follow-up; a second run is checking the completed follow-up.

The first golden rerun exposed an unsupported sample-derived count in P3. The workflow now uses a read-only, scoped distinct-count operation when it can identify one unambiguous event type and a supported ID field from evidence; otherwise it withholds incident-wide counts. Aggregate provenance is shown with the answer. The live results file is a test artifact, not an approval or a source of verified claims. Golden root-cause and guardrail judgments still require review.

The ten-question baseline is recorded in `evaluation/results/results-2026-12-16.json`. Four incident questions completed; four other questions failed and two safety prompts were rejected by guardrails. For the four completed incident answers, cited IDs belonged to their verified timelines, but this is not independent support verification for every claim. Before/after event recall at 12 was approximately P1 19.0%/76.2%, P2 90.9%/100%, P3 0%/3.84%, and P4 0%/66.7%; the scoring definition is in `evaluation/golden.py`. The baseline P3 sample-derived count was wrong and must not be used. The subsequent `results-p3-retry.json` records the scoped count of 312 with valid example IDs. `results-q1-retry.json` records a completed no-incident retry, while `results-g1-retry.json` records a credential-disclosure rejection. The earlier P4 retry omitted the demand increase; a later retry includes it as a cited observation while leaving causation unverified. Root-cause quality and overall golden acceptance remain open. These results predate subsequent prompt and safety changes and should not be interpreted as a full guardrail pass rate.

A subsequent live browser run completed the initial investigation, report approval, source inspection, reload, and a ledger follow-up through its report approval; its temporary schema was removed. The browser assertion checks that the follow-up answer addresses the ledger question, not whether every factual claim is semantically supported. The sale-traffic answer still requires quality improvement.

A later P4 retest appended the source-linked 1000-to-4000 request-rate observation while labeling causation unverified. A ledger follow-up retest incorrectly asserted that no entries were missed based on a sample; the current workflow now withholds such unsupported absence claims. The P3 scoped aggregate and its sample citations passed a targeted live retest. These targeted checks do not replace a fresh complete golden evaluation or semantic claim review.

The final live browser run completed the initial investigation, remediation and report review, original-source inspection, reload, and a ledger follow-up through report review. Its temporary schema was removed. This verifies the workflow and that the follow-up addresses the ledger question; it is not a semantic audit of every claim. The full ten-question golden baseline has not been rerun after all fixes, and complete semantic support and guardrail-pass measurements remain unverified.
