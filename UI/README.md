# PayLoom incident chat

## PayLoom V1

The V1 application is served by `API.app`. Its chat workspace uses the supplied PayLoom prototype's visual design and connects to the configured investigation API. Chats, progress, evidence, source lookups, review decisions, and reports come from that API. The timeline, trace, and measurement views use the records returned for the investigation. Follow-ups use saved incident findings when possible and ask for a decision before starting another investigation. The report dialog downloads a PDF for the selected investigation.

For the V1 environment and isolated-schema requirements, see [LOCAL_SETUP.md](../LOCAL_SETUP.md).

## Docker session chat

Open [PayLoom](http://127.0.0.1:8080) after starting the two containers below. The landing page starts a blank chat. Submit a question to create a session. Each tab has its own conversation URL. The sidebar lists this browser owner's sessions for the configured datasets. Each conversation stays pinned to its original evidence.

## Proactive Warroom

Choose **Proactive Warroom** in the PayLoom workspace picker. The sidebar uses the War Room's collapse control, mobile drawer and saved light or dark appearance.

The Incidents landing page shows the 09:00 IST Object Storage upload and the retained publish attempts in execution-time order. Expand an attempt for its start, outcome, and target log date. This is the uploader's receipt. Graph investigations and detector readings have their own records below it. Set `PAYLOOM_UPLOAD_RECEIPT_DIR` on the backend to the private directory containing the scheduled uploader's IST-dated `YYYY-MM-DD.jsonl` receipts. It must be readable by the server. The app reads summaries locally. Leave the directory unset to keep this data unavailable.

**Last replay batch** identifies the latest READY batch by publication time when the detector is in replay mode. Its log coverage is shown separately, so a newly ingested overlap can be the latest job even when it contains older events. Select another receipt to inspect its triggers. The availability and latency graphs show recorded measurements and their rule thresholds. A linked trigger identifies the investigation and whether that receipt opened or reused it. Opening a link reads the saved investigation. The detector comparison remains available for per-window rule and SVM results.

| Section | What opens |
| --- | --- |
| Chats | The stored conversation for each automatically opened investigation. Select a turn to see its question, response, citations and current review gate. |
| Incidents | Ingestion runs, including quiet runs, with the investigations each opened. Open an incident to see the trigger, log findings, recovery observations, timing and review history. |
| Review | Outstanding decisions. Each link opens the existing graph turn that needs an engineer. |
| Reports | Reports that received final sign-off. Each report links to the approved version of its turn. |

Under **Incidents**, expand **Detector comparison** to compare rule verdicts and Oracle One-Class SVM shadow scores. The included diagram shows what each detector measures and the outcomes for **Payment failures**, **Healthy traffic**, **Slow checkout** and **Previously investigated logs**. Use the event-time filters for the two-minute windows in your browser’s timezone. In the October 14 replay, compare 02:06–02:08 IST with 05:00–05:02 IST. Only a rule opens an investigation.

Case and chat URLs can be bookmarked. Switching back to **War Room** restores the manual conversation and its draft in the same tab.

### Investigation reuse

The proactive inbox matches each observed spike to a case **before** the dispatcher starts LangGraph. It records which READY snapshot opened the case, and which later snapshots matched an existing source event or continued the same rule episode. The original evidence snapshot, conversation and pending human review stay pinned. A fresh episode after recovery gets a new investigation. Reloading the same snapshot is idempotent.

In **Incidents**, each ingestion shows its new and reused cases. Open **Investigation reuse** on a case to see its source snapshots and match reasons. A reused case requires no extra graph start. The count measures case reuse rather than an estimate of tokens saved.

To see a cache hit locally, add `--with-overlap` to the replay command below. It ingests the two-minute night spike as a distinct fourth snapshot. Select **Previously investigated logs** and open a trigger to revisit the original investigation.

For a running local replay on port 18783, run the following from the repository root with the UI built and Chrome installed.

```sh
PAYLOOM_PORT=18783 npm --prefix UI run test:proactive
```

The browser check observes the spike and quiet windows and opens a review without submitting a decision. Set `PAYLOOM_PROACTIVE_SCREENSHOTS` to an output directory to save `spike-window.png`, `quiet-window.png` and `graph-review.png`. For the initial empty-inbox test, start the replay with `--wait-for-ready` and point `PAYLOOM_REPLAY_READY_MARKER` at its local `publish-ready` path. The test releases that fixture once the empty inbox is visible. The replay uses deterministic local graph adapters and can display recorded Oracle model scores. [Replay entry point](../evaluation/proactive_replay.py)

### Reproduce the comparison

From the repository root, use a Python virtual environment and install the replay dependencies. The simulation reads the October seed from the existing PayLoom generator. It needs no Wallet to replay a previously scored sample.

```sh
python -m pip install -r evaluation/requirements-proactive.txt
npm --prefix UI ci
npm --prefix UI run build
python -m evaluation.proactive_replay --directory .local/proactive-replay --scores /path/to/verified-shadow-receipt.json --port 18783
```

Open `http://127.0.0.1:18783/#/proactive`. To exercise rules independently, omit `--scores`; the UI labels the shadow verdict unavailable. The replay validates the receipt against the exact service windows, coverage and count features before displaying its scores. Each window spans two minutes. The review timestamp records a human decision; reaching an approval gate leaves it empty.

To train and score on Oracle, set the private `PAYLOOM_SVM_DB_USER`, `PAYLOOM_SVM_DB_PASSWORD` and `PAYLOOM_SVM_DB_DSN` for a scoped test schema with table and mining-model creation privileges. Wallet connections additionally use `PAYLOOM_SVM_DB_WALLET_DIR` and `PAYLOOM_SVM_DB_WALLET_PASSWORD`. Use a fresh output path each run. The generated model name is in the receipt.

```sh
python -m evaluation.proactive_sample --directory .local/proactive-sample
python -m RAG.ingestion.proactive_shadow --training-day 2026-10-13 \
  --evaluation-start 2026-10-14T00:00:00+05:30 \
  --windows .local/proactive-sample/windows.json --out .local/proactive-sample/scores.json
```

The model learns four counts per service window (events, requests, warnings and errors) from healthy windows on the preceding day. It can flag traffic changes across several services. The rules use operational measurements: a five-percentage-point rise in gateway 504s, a ten-point drop in payment success, or a p95 of at least four seconds alongside a full worker pool within two minutes. A correlated pair of availability triggers opens one investigation. Each rule retains the original evidence location. Neither classification establishes root cause.

### Connect the ingestion feed

Configure the importer and the graph with the same private `PAYLOOM_PROACTIVE_FEED_JSON` containing `environment`, `stream`, `namespace`, `bucket`, `prefix` and an explicit `services` list. The prefix is an object-key prefix without a trailing slash. Set `PAYLOOM_SVM_MODEL` to the trained model for live shadow scores. The graph can use a read-only scoring connection in the model schema. Configure the normal graph roles, evidence and checkpoint stores as described in the [API guide](../API/README.md).

The loader provisions `PLP1_PROACTIVE_READY` through its schema setup and stages a receipt in the same transaction that publishes the dataset. The graph needs read access to the authorized evidence and receipts, and permission to update `PLP1_PROACTIVE_READY.consumed_utc`. The inbox retains a durable case ID for each episode and the original dataset for investigation. Recovery observations update the case. Existing READY datasets can be explicitly admitted by calling the loader's `backfill_ready` for that dataset.

Set `PAYLOOM_PROACTIVE_DISPATCH=paused` and restart the graph to continue collecting windows and shadow scores while holding new investigations. Switch back to `enabled` to drain the pending cases. A local operator can retry a terminal dispatch using `python -m API.proactive_store --retry-failed CASE_ID` in the same private feed environment. The retry reuses the original case ID.

For the optional private Compose graph, set `PAYLOOM_GRAPH_ENV_FILE` and `PAYLOOM_GRAPH_SECRETS_DIR`, prepare the writable `.local/proactive` bind mount for the configured UID/GID, then start the stack with `docker compose -f compose.yaml -f compose.proactive.yaml up --build`. This is a single-operator loopback configuration.

## Run with Oracle and OCI

Run from the repository root with Docker Compose. The backend needs the private retrieval env file and wallet described in [the retrieval guide](../RAG/retrieval/README.md). With no dataset override, Compose uses the six-service INC-001 pilot. Set `PAYLOOM_TEAM_DATASET_ID` to a [full snapshot](../RAG/README.md) to search eight services on 14–15 December 2026. Set `PAYLOOM_PREVIOUS_DATASET_ID` to the original pilot ID to keep its chats available. The example uses a local OCI API-key profile. Use only the private key that matches the profile named in the env file.

```sh
mkdir -p .local/chat
chmod 700 .local/chat
export PAYLOOM_UID=$(id -u) PAYLOOM_GID=$(id -g)
export PAYLOOM_CONFIG="$HOME/.config/payloom"
export OCI_CLI_CONFIG_FILE="$HOME/.oci/config"
export PAYLOOM_OCI_KEY_FILE=/absolute/path/to/profile-key.pem
docker compose up --build -d --wait
docker compose ps
```

Use `docker-compose` in place of `docker compose` with the standalone CLI. Set `PAYLOOM_PORT` to override port 8080. Set `PAYLOOM_TEAM_DATASET_ID` to use another READY dataset covering this room. If large OCI requests fail with TLS record errors on a local connection, set `PAYLOOM_PACE_OCI_UPLOADS=1` before starting. It sends the same signed bytes in smaller writes with a short delay. Certificate and hostname checks remain enabled.

Nginx serves the React bundle and proxies same-origin API requests to the internal FastAPI service. Only the UI port is published, on loopback. The API runs one process, owns the SQLite session store in `.local/chat` and mounts the wallet, env file, OCI config and key read-only. Protect the store like the source evidence. Restarting the containers retains it. Use the same host name and browser profile to restore history. This service uses a browser ownership cookie and has no user login. Keep it on loopback.

## Investigate

- Choose **Auto** or **OCI · Gemini 2.5 Flash**. Both use Cohere retrieval and Gemini assessment for the overnight investigation. Exact trace, metric, certificate, failover and saturation checks use scoped Oracle queries. The menu reads the server's model profiles.
- Ask **Why did payments fail around 2 a.m.?** Open the timeline, request trace, or all retrieved logs. Measurements come from the approved window and have their own source links. They do not influence the model ranking.
- Click a source to inspect the exact object, line number, fields and event ID. Choose **Use this trace** and ask **Show this trace**. A direct trace ID or citation such as **Show E1** takes priority. E numbers refer to the previous evidence-bearing turn.
- After an investigation or a runbook decision, ask **How big was the impact?** On the two-day dataset, open **Investigation steps** to see which measurement the Impact Analyst checked in Oracle.
- Watch the investigation steps appear as the search runs. Expand **Investigation steps** above a finished answer to see each update and its time.
- Select **Report** to preview or download a PDF of the findings, measured impact, suggested runbook and review decision. Each answer with evidence and each runbook decision creates a version. Open the source lines in the report sidebar to inspect the logs.
- When evidence supports a runbook, approve, reject or select an applicable alternative. For high risk, type the selected ID exactly. The [session API](../API/README.md) records the decision and creates a new report version. An engineer executes the procedure separately.

## Check changes

From `UI/`, run `npm ci`, `npm test` and `npm run build`. The existing `npm run test:browser` checks the separate V1 application. With Docker running, use `npm run test:session` for the live session workflow. It uses Chrome, creates a private test conversation and sends the payment question to OCI. Set `PAYLOOM_CHROME` to override the local Chrome path.

## Full-snapshot checks

Use the same port as the running containers. For example, with `PAYLOOM_PORT=8081` in the private Compose env file, open [PayLoom on 8081](http://127.0.0.1:8081) and run these commands from the repository root.

```sh
export PAYLOOM_PORT=8081
python3 -m evaluation.session_golden
npm --prefix UI run test:session
```

The first command after the export saves the ten questions, expected outcomes, actual replies, timings and citation counts in `evaluation/results/session-golden.json`. The browser test creates its own sessions and records sample review decisions. Neither test runs remediation.
