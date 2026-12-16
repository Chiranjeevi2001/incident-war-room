# INC-001 investigation workspace

## PayLoom V1

The V1 application is served by `API.app`. Its chat workspace uses the supplied PayLoom prototype's visual design and connects to the configured investigation API. Chats, progress, evidence, source lookups, review decisions, and reports come from that API. The timeline, trace, and measurement views use the records returned for the investigation. Follow-ups use saved incident findings when possible and ask for a decision before starting another investigation. The report dialog downloads a PDF for the selected investigation.

For the V1 environment and isolated-schema requirements, see [LOCAL_SETUP.md](../LOCAL_SETUP.md). The instructions below describe the separate legacy local workspace.

Enter **Night payment failures**, choose a model and submit **Why did payments fail around 2 a.m.?** Submitting a question shows the investigation activity as the server reports it. For the matched INC-001 failure, the first result identifies the payment trace and shows the first observed failure, payment timeout and gateway response with their individual times and citations. The earlier deployment has its own trace. Its target, pool limit and timing explain why it is a likely trigger. Other results retain the model assessment and show the trace IDs available in their cited records. The service trace links timestamped records with the same trace ID. A separate panel shows measured impact and the complete source timeline is expandable. The model and total response times come from the recorded run. Open a citation to inspect the source object, original line, trace and fields. Ask **Show E4** to inspect that record within the same session.

## Agents

Open **Agents** in the sidebar to explore the chat stages, how log retrieval grounds an answer, and which session data survives a reload. The LangGraph tab describes the workflow on the team’s `Agent-orch` branch and links to its executable definition. For a specific run, open its conversation and expand **Investigation steps**.

## Sessions and final reports

Expand **Incidents → War rooms → PayLoom / INC-001** to see your dated sessions. Open a session to return to its conversation, or choose **Final report** and a saved version. On the landing page, **Start new session** opens an empty chat. **Resume previous** restores the most recently updated conversation that contains a question. The card shows its title. The sidebar’s **New session** action also starts an empty chat. The generic `#chat` link opens the landing page. A link containing a session ID opens that saved session directly. Each browser tab keeps its own selection. The sidebar offers older sessions in pages.

A completed turn with evidence saves a report version. The report references the original questions, timings, answers and log records through that turn. A later failure or empty search leaves earlier versions available. Open a citation and select **Use this trace for follow-ups** to pin that trace to the session. The composer shows the pinned ID and a **Clear** action. An explicit citation or trace in a question takes priority.

## Run locally

From the repo root on macOS or Linux with Python 3.11+ and Node.js 18+:

```sh
python3 -m venv .venv
.venv/bin/pip install -r API/requirements-local.txt
cd UI
npm ci
npm run build
cd ..
.venv/bin/python -m API.local_chat
```

Open [the local workspace](http://127.0.0.1:8765). The server and browser use the same loopback origin. A fresh checkout uses the small, redacted December 15 excerpt. Set `PAYLOOM_ROOM_SNAPSHOT` to a frozen INC-001 export before startup to use the larger six-service sample.

## Models and evidence

The on-device profiles discover locally installed Qwen weights. Start Ollama locally, then run `ollama pull qwen2.5:1.5b` or `ollama pull qwen2.5:0.5b` to enable a profile. Auto selects an installed model. **Evidence only** returns original log observations and leaves the model duration empty. The local snapshot path selects records by their fields, service and trace before using the shared timeline and citation resolver.

To run against a READY pilot with the team's OCI models, start the backend with the server-side dataset and retrieval settings in the API guide. That mode uses Oracle retrieval, Cohere Embed 4, Cohere Rerank 4 Fast and Gemini 2.5 Flash assessment. [Backend and configuration](../API/README.md) · [Retrieval library](../RAG/retrieval/README.md)
