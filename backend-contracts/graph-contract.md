# Investigation graph and component contracts

**The evidence retrieval component is implemented; graph and agent orchestration remain proposed.** One retriever node per search. No planner-worker fan-out, no `operator.add` reducer for candidates. Individual nodes update only the state keys they own.

## Graph flow

```mermaid
flowchart LR
    IN[Input and access] --> C[Commander and clarification]
    C --> P[Retrieval plan]
    P --> R[Scoped retrieval]
    R --> RR[Group and OCI top 30]
    RR --> L[Gemini lead assessment / up to 12 groups]
    L --> T[Exact timeline and trace expansion]
    T --> A[RCA analyst]
    A --> S[Skeptic]
    S -- "weak, retry allowed" --> C
    S -- "inconclusive / budget exhausted" --> W[Scribe]
    S -- "supported" --> RB[Approved runbook lookup]
    RB --> HR[Engineer review or runbook gap]
    HR --> W
    W --> REV[Engineer reviews report]
    REV --> END[Incident response and record]
```

The runbook review can loop back for requested changes, subject to a separate revision limit and policy recheck. If no runbook matches, the user may supply a solution or skip. A separate optional owner-review workflow manages a draft; it must not block the incident report.

## Graph state contract

The following is the logical shared-state schema. This is a contract, not executable Pydantic or a claim that LangGraph automatically validates every partial update. The implementing team should define and test actual typed models. Store raw structured data, not prompt strings or embedding vectors.

| Field | Type | Owner / semantics |
| --- | --- | --- |
| `incident_id` | string | Stable external investigation ID; server-generated. |
| `thread_id` | string | Server-generated LangGraph thread identifier, access-controlled and mapped to incident. |
| `dataset_id` | string | Pinned READY snapshot for the investigation; never silently switch between retries. |
| `question` | string | Original incident request. |
| `incident_time` | aware datetime or null | Null triggers clarification when time cannot be inferred safely. |
| `timezone`, `service_hint`, `environment` | string or null | User context, validated against policy and allowed service catalog. |
| `access_allowed`, `access_reason` | boolean/null, string/null | Decision summary; trusted authorization remains outside model-controlled state. |
| `clarification_question`, `clarification_response` | string/null | Human clarification, validated as untrusted input. |
| `retrieval_plan` | RetrievalPlan/null | `window {start,end}`, `affected_services[]`, `services[]`, `search_query`, `reason`. Map these fields plus the original question and dataset into `RetrievalRequest`. No worker tasks. |
| `investigation_round` | integer | 0 initial search; 1 and 2 are deeper searches under the proposed policy. |
| `max_investigation_rounds`, `max_window_minutes` | integer | Informational copy of server policy; never accept a client/model increase. |
| `candidates` | RetrievedChunk[] | Current retrieval results; replace on every search. |
| `evidence_selection` | EvidenceSelection/null | Current combined top-30 shortlist, up to 12 selected groups, nullable lead, signal grades, unknowns, coverage, follow-up suggestion and timings. Replaces the earlier `ranked_chunks` contract. |
| `prior_evidence` | EvidenceSelection/null | Explicit prior selection for a budgeted follow-up; the adapter re-reads and authorizes its source IDs within the active window. |
| `timeline` | EventEvidence[] | Exact authorized events; preserve original structured fields and source citations. |
| `hypotheses` | Hypothesis[] | Cited claims with supporting/contradicting event IDs and unknowns. |
| `skeptic_review` | SkepticReview/null | Verdict, reason, missing evidence and targeted next search. |
| `coverage` | object | Complete/partial/unknown and warnings, derived from reliable dataset metadata. |
| `runbook_proposal` | RunbookProposal/null | Approved catalog reference, applicability and evidence; details only if catalog supports them. |
| `runbook_policy_passed`, `runbook_policy_reason` | boolean/null, string/null | Deterministic policy output. |
| `human_review` | HumanReview/null | Proposal ID, reviewer identity, decision, timestamp and comment. |
| `review_revision_count` | integer | Bounded by server-side review revision policy. |
| `human_solution` | object/null | Explicitly labeled unverified human-supplied solution and author. |
| `runbook_draft_id`, `runbook_draft_status` | string/null | Optional separate workflow; pending draft is not an approved runbook. |
| `report_draft`, `report_review` | object/null | Scribe output and explicit engineer review. |
| `status`, `final_response` | enum, string/null | UI-visible lifecycle and final output. |

`RetrievedChunk` and `EventEvidence` are specified in [evidence-contract.md](evidence-contract.md). A hypothesis uses `supporting_event_ids`, `contradicting_event_ids`, `unknowns`, qualitative `confidence`, and `confidence_reason`. Event references always carry dataset context. Do not use confidence as a calibrated probability.

## Node-by-node contracts

| Node | Reads | Writes / route |
| --- | --- | --- |
| Input/access guard | Request and trusted principal | Allowed/denied; refuse before retrieval. |
| Commander | Question, scope, service map, prior evidence gaps, trusted limits | Clarification or bounded retrieval plan. Initial ±15 minutes is proposed, not guaranteed. |
| Clarification | Clarification question | Validated response; resume the same thread and recheck access. |
| Grouped retrieval | Authorized `RetrievalRequest`, optional prior selection | `retrieve_evidence` runs scoped window search, exact grouping, OCI top 30 and validated lead assessment; replace `evidence_selection`. A lead is a suggestion for the Analyst, not a confirmed RCA. |
| Timeline | EvidenceSelection, trusted context | `build_timeline` returns all selected originals and authorized WARN/ERROR trace siblings, including original `fields`, ordered and deduped by `(dataset_id,event_id)`. |
| RCA | Timeline and question | Hypotheses; no invented evidence IDs. |
| Citation validator | Hypotheses and authorized evidence store | Reject unresolved/unauthorized citations before a hypothesis is used or output. ID existence alone does not establish semantic support. |
| Skeptic | Hypotheses, timeline | Supported / targeted follow-up / insufficient evidence; explain gaps and alternatives. |
| Runbook recommender | Supported hypothesis, approved catalog | Applicable runbook proposal or no-match; treat runbook text as untrusted data. |
| Policy check | Proposal, catalog, environment and trusted rules | Pass/fail; recheck after every revision. |
| Human review | Proposal snapshot and revision | Record approve / reject / request changes; no action execution. |
| Scribe | Evidence, outcome, decision and uncertainties | Report draft with citations. Do not state remediation was executed unless independent authorized evidence confirms it. |
| Report review | Draft, authenticated engineer | Approve, edit with citation recheck, or reject; persist result. |

## Limits and error handling

- Proposed defaults: initial ±15 minutes, at most 2 deeper-search rounds, at most 360 minutes in a query window, 15 source windows per service, 30 shortlisted groups, 12 selected groups and 2 runbook revisions. The exact timeline has no fixed event cap. These are policy choices, not generator guarantees. Check on every new plan and trace expansion.
- Derive trusted max limits, authorized services and permissible time range on the backend. Neither a state field nor model output grants authority.
- Validate Pydantic objects at API and node boundaries and check merged state before sensitive operations. No naive datetimes; normalize to UTC for arithmetic. Confirm how the installed LangGraph version validates graph state and partial updates; do not assume Pydantic rejects invalid writes at the exact point they occur.
- For `investigate_further`, only route back if `investigation_round < policy_max_deeper_rounds`; increment once when starting the next search. Once exhausted, use inconclusive path, not a guessed cause.
- On retry, replace current `candidates`/`evidence_selection`. Pass the previous selection explicitly as `prior_evidence`; the adapter re-resolves and deduplicates its source events in the pinned dataset and active authorized window. Do not accidentally keep stale hypotheses as current.
- Retrieval and model failures are `failed` or a clearly described degraded outcome, not `insufficient_evidence`. Do not label an unsearched or unauthorized time period healthy.
- Validate every cited ID against authorized source records, then run semantic support checks. No model prompt or OCI guardrail replaces deterministic limits and access checks.

## Checkpoints, Scribe and audit

Use a stable server-generated thread ID with a checkpointer; resume `interrupt` using the same thread. Proposed deployment uses the Oracle-backed `langgraph-oracledb` saver, subject to validation with the actual database version, installed package and schema privileges. Checkpointer setup creates tables; provision with the agreed credentials. A paused thread must survive process restart before claiming durable resume. Node code before an interrupt must be safe to rerun. Keep checkpoints distinct from durable incident decision/report records; safeguard both and store no secrets.

Scribe writes **only from retrieved/cited evidence and recorded user decisions**. It drafts a report; engineer approves or edits. Report approval does not publish or execute remediation. If no applicable runbook exists, a supplied solution is clearly labeled human-supplied/unverified. The graph asks for a separate explicit publication approval before appending that procedure to the catalog. The current no-auth demo records the configured principal as an audit label; authentication must replace that attribution before shared deployment. Catalog approval does not execute remediation or assess its risk.
