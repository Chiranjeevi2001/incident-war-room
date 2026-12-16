# INC-001 investigation workspace

Enter **Night payment failures**, choose a model and submit **Why did payments fail around 2 a.m.?** Submitting a question shows the investigation activity as the server reports it. A completed INC-001 result highlights a likely trigger when the configuration change, pool exhaustion and downstream errors match. The service trace links timestamped records with the same trace ID. A separate panel shows measured impact and the complete source timeline is expandable. The model and total response times come from the recorded run. Open a citation to inspect the source object, original line, trace and fields. Ask **Show E4** to inspect that record within the same session.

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
