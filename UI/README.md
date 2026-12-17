# PayLoom incident chat

## PayLoom V1

The V1 application is served by `API.app`. Its chat workspace uses the supplied PayLoom prototype's visual design and connects to the configured investigation API. Chats, progress, evidence, source lookups, review decisions, and reports come from that API. The timeline, trace, and measurement views use the records returned for the investigation. Follow-ups use saved incident findings when possible and ask for a decision before starting another investigation. The report dialog downloads a PDF for the selected investigation.

For the V1 environment and isolated-schema requirements, see [LOCAL_SETUP.md](../LOCAL_SETUP.md).

## Docker session chat

Open [PayLoom](http://127.0.0.1:8080) after starting the two containers below. The landing page starts a blank chat. Submit a question to create a session. Each tab has its own conversation URL. The sidebar lists this browser owner's sessions for the configured datasets. Each conversation stays pinned to its original evidence.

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

- Choose **Gemini 2.5 Flash**, **Gemini 2.5 Flash-Lite** or **Grok 4.20**. **Auto** uses Flash. The selected model receives redacted investigation data via OCI. Cohere handles search embeddings and reranking. Exact trace, metric, certificate, failover and saturation checks use scoped Oracle queries. The menu reads the server's model profiles.
- Ask **Why did payments fail around 2 a.m.?** Open the timeline, request trace, or all retrieved logs. Measurements come from the approved window and have their own source links. They do not influence the model ranking.
- Open **Request trace** to follow one payment across services. Choose a trace ID to load its events in the original search window. Each step opens the source log. The elapsed time spans the first and last recorded events. If the lookup fails, the view labels the saved events as partial and offers a retry.
- Scroll through **All logs** within the answer. Click a source to inspect the exact object, line number, fields and event ID. Choose **Use this trace** and ask **Show this trace**. A direct trace ID or citation such as **Show E1** takes priority. E numbers refer to the previous evidence-bearing turn.
- After an investigation or a runbook decision, ask **How big was the impact?** On the two-day dataset, the answer separates verified facts from possible customer experiences and gives a next check. Open **Investigation steps** to see which measurement was checked in Oracle.
- Ask **How should I communicate the fix with the customers?** after an investigation. **Copy customer update** copies just the current draft. The recovery checklist, citations and example for after verification stay in the chat. Nothing is sent.
- Watch the investigation steps appear as the search runs. Expand **Investigation steps** above a finished answer to see each update and its time.
- Steps follow the work performed for that question. A model review of the shortlisted groups comes before timeline building. The backend then checks the cited records against the timeline. Direct log lookups skip model review.
- Select **Report** to preview or download a PDF of the findings, up to five timeline highlights in IST, measured impact, suggested runbook and review decision. Each answer with evidence and each runbook decision creates a version. Open the source lines in the report sidebar to inspect the logs.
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
