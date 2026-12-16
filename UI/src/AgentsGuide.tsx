import { useState } from "react";
import type { SessionSummary } from "./IncidentSidebar";
import { sessionPath, type Profile, type Room } from "./sessionNavigation";
import "./agentsGuide.css";

const topics = ["Chat workflow", "Retrieval & RAG", "Session memory", "LangGraph"] as const;
type Topic = (typeof topics)[number];
type Role = { name: string; job: string; detail: string };

const graphSource = "https://github.com/Chiranjeevi2001/incident-war-room/blob/3c1b6a65e774b4373cb0b54b60be18009b61e32c/Agents/graph.py#L414-L430";
const retrievalSource = "https://github.com/Chiranjeevi2001/incident-war-room/blob/c5fcc23b638ad56c4ac4515489197ab958c24a00/RAG/retrieval/README.md";

const chatRoles: Role[] = [
  { name: "Incident Commander", job: "Decides whether the room can answer the question.", detail: "The local API checks the question against the incident window and allowed services. It recognizes a trace ID or a citation such as E4. If the time is outside the room or a reference is ambiguous, it returns a clarification before model generation." },
  { name: "Evidence Retriever", job: "Finds source records that match the question.", detail: "The snapshot path searches grouped log records using question terms, service names and failure signals. A trace lookup instead follows the exact ID. With the Oracle retrieval adapter enabled, a broad question uses hybrid search over the authorized dataset." },
  { name: "Timeline Builder", job: "Reconstructs the request from original log events.", detail: "It expands relevant trace siblings, removes duplicate event IDs and orders the records by time. Each displayed event points back to its source object and line. A deployment can help explain a failure while keeping its own trace ID." },
  { name: "Answer composer", job: "Turns selected evidence into a cited response.", detail: "On the snapshot path, Auto selects an available local Qwen model through Ollama. It chooses from redacted observations carrying source references. Evidence only returns observations directly. A separately configured synthetic fixture can use Gemini. The chat records the actual model duration when a model runs." },
  { name: "Citation check", job: "Verifies references before saving the turn.", detail: "The API checks each E-number in the answer against the timeline for that turn. An unknown reference fails the turn. A valid reference lets you inspect the original log, but establishing a cause still requires evidence." },
];

const graphRoles: Role[] = [
  { name: "Commander", job: "Builds a scoped retrieval plan or asks for clarification.", detail: "It receives the question, service hint, permitted service map, incident time and any feedback from the Skeptic. Code validates the chosen services and time window before retrieval." },
  { name: "Analyst", job: "Proposes hypotheses from the ordered evidence.", detail: "It receives preceding changes, a bounded selection of timeline events, coverage and retrieval warnings. Its hypotheses must cite event IDs that were visible to the model." },
  { name: "Skeptic", job: "Challenges the hypotheses and determines the next step.", detail: "It checks support and coverage. A supported hypothesis can go to a runbook. A request for more evidence can return to the Commander for up to two further investigations. An inconclusive case goes to the Scribe with its gaps." },
  { name: "Runbook agent", job: "Proposes a catalog procedure for a supported hypothesis.", detail: "Its input includes the hypothesis, services identified from the supporting events and the catalog. Code validates the proposed entry and its applicability. An engineer reviews the proposal or handles a gap in the catalog." },
  { name: "Scribe", job: "Drafts the investigation report for human review.", detail: "It combines the timeline, hypotheses, Skeptic verdict, coverage and recorded decisions. The graph verifies cited event IDs and checks the report, then pauses for an authorized reviewer." },
];

function Roles({ roles }: { roles: Role[] }) {
  return <div className="guide-roles">{roles.map((role) => (
    <details key={role.name}>
      <summary><span><strong>{role.name}</strong><span>{role.job}</span></span></summary>
      <p>{role.detail}</p>
    </details>
  ))}</div>;
}

export function AgentsGuide({ room, profiles, recentSession }: {
  room?: Room; profiles: Profile[]; recentSession?: SessionSummary;
}) {
  const [topic, setTopic] = useState<Topic>("Chat workflow");
  const team = profiles.some((profile) => profile.id === "team-gemini" && profile.available);
  return (
    <section className="landing agent-guide">
      <h1>Agents and tools</h1>
      <p className="intro">Follow an incident question from service logs to a cited answer, then see what the next turn remembers.</p>
      <div className="guide-topics" role="group" aria-label="Guide topics">
        {topics.map((item) => <button key={item} type="button" aria-pressed={item === topic} onClick={() => setTopic(item)}>{item}</button>)}
      </div>
      {topic === "Chat workflow" && <section className="guide-panel" aria-labelledby="guide-chat">
        <h2 id="guide-chat">What happens when you press Send?</h2>
        <p>The INC-001 chat runs a Python workflow. Its activity feed records the stages reached by your question. Scope checks, trace joins and citation validation run in code. Model use depends on the selected profile and the evidence found.</p>
        {room && <p className="guide-context"><strong>Room data</strong> {room.dataset_label}</p>}
        <Roles roles={chatRoles}/>
        {team && <p>The configured Oracle adapter performs the answer assessment with Gemini. Those turns show an Evidence assessment step when the model runs.</p>}
        {recentSession && <a className="guide-link" href={"#" + sessionPath(recentSession.id, "chat")}>View investigation activity in “{recentSession.title}”</a>}
      </section>}
      {topic === "Retrieval & RAG" && <section className="guide-panel" aria-labelledby="guide-rag">
        <h2 id="guide-rag">What evidence reaches the model?</h2>
        <p>Retrieval-augmented generation (RAG) grounds the answer in log records found for this investigation. A chunk helps locate evidence. The individual event supplies the time, trace ID and source line you can cite.</p>
        {profiles.length > 0 && <p className="guide-context"><strong>This server</strong> {team ? "Oracle dataset with OCI retrieval and assessment" : "Local snapshot retrieval"}</p>}
        <h3>Local snapshot</h3>
        <p>The retriever matches terms and failure signals in the scoped logs. The timeline builder resolves the original records and the composer receives redacted observations. This path works offline with Evidence only.</p>
        <h3>Oracle 26ai and OCI</h3>
        <ol>
          <li><strong>Index the logs.</strong> Group each service’s events into two-minute windows. Busy windows split around 800 estimated tokens with up to two whole events of overlap. OCI Cohere Embed 4 encodes each document as a 1,536-dimensional vector.</li>
          <li><strong>Retrieve in scope.</strong> Embed the question with the query encoder setting. Filter by dataset, service and time. Combine cosine similarity and exact Oracle or HTTP code matches using reciprocal rank fusion.</li>
          <li><strong>Rank candidate groups.</strong> Group requests and changes, then use OCI Rerank 4 Fast to shortlist up to 30 groups. Gemini assesses possible leads, and the selector keeps up to 12 groups for the timeline.</li>
          <li><strong>Cite the originals.</strong> Fetch the selected events and relevant trace siblings. Verify their original IDs, sort them by timestamp and attach the source object and line.</li>
        </ol>
        <a className="guide-link" href={retrievalSource} target="_blank" rel="noreferrer">Read the team retrieval implementation notes ↗</a>
      </section>}
      {topic === "Session memory" && <section className="guide-panel" aria-labelledby="guide-memory">
        <h2 id="guide-memory">What carries into a follow-up?</h2>
        <p>Resume restores a saved conversation. Start new session opens an empty transcript with its own trace context, even in the same incident room.</p>
        <dl className="guide-memory">
          <dt>Conversation and reports</dt><dd>SQLite stores ordered turns, agent activity, timings and cited evidence under the owner, room, dataset and session. A completed turn with evidence creates a report version. Reading a saved report requires no model call.</dd>
          <dt>Working context</dt><dd>A follow-up uses the last completed turn with evidence in this session. An explicit trace ID or citation takes priority. Opening a cited log and choosing <strong>Use this trace for follow-ups</strong> pins a trace for later references.</dd>
          <dt>Navigation cache</dt><dd>The server briefly caches pages of session summaries by owner, room, dataset and revision. The browser keeps sidebar preferences per tab. Clearing the list cache leaves the saved transcript in SQLite.</dd>
        </dl>
        <div className="guide-example"><h3>“Which services did that trace go through?”</h3>
          <p>A prior answer may cite both a failed payment and a separate deployment. With a pinned or uniquely identifiable trace, the retriever can follow it across services. With multiple candidate traces, or no prior evidence in a fresh session, it asks for an ID or citation.</p>
        </div>
      </section>}
      {topic === "LangGraph" && <section className="guide-panel" aria-labelledby="guide-graph">
        <h2 id="guide-graph">How the team’s LangGraph works</h2>
        <p>The <code>Agent-orch</code> branch defines and compiles a 15-node <code>StateGraph(IncidentState)</code>. Five roles call configured OCI agent endpoints. The local INC-001 chat uses a separate Python entry point.</p>
        <h3>Investigation flow</h3>
        <p>Guard → Commander → Retrieve → Rank → Timeline → Analyst → Skeptic. From there the graph can request a deeper search, propose a runbook for review, or send the available evidence to the Scribe.</p>
        <Roles roles={graphRoles}/>
        <h3>Pause and resume</h3>
        <p>Clarification, runbook decisions and final report review can pause the graph. Its configured runtime saves checkpoints in Oracle, loads them by thread ID and checks authorization before resuming. The local chat stores its own sessions in SQLite.</p>
        <a className="guide-link" href={graphSource} target="_blank" rel="noreferrer">Open the graph definition and its transitions ↗</a>
      </section>}
    </section>
  );
}
