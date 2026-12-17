import React, { useEffect, useMemo, useState } from "react";
import { deriveIncident, type Source } from "./incidentEvidence";

type Milestone = { name: string; detail: string; at?: string };
export type Turn = {
  id: string;
  question: string;
  answer: string;
  status: string;
  requested_model?: string;
  model_label: string | null;
  model_ms: number | null;
  elapsed_ms: number | null;
  created_at?: string;
  error: string | null;
  activity: Milestone[];
  timeline: Source[];
};
type Inspect = (event: Source) => void;
type Incident = ReturnType<typeof deriveIncident>;
const timeIST = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Kolkata",
  hour12: false,
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
});

function clock(value: string) {
  const time = Date.parse(value);
  return Number.isFinite(time) ? timeIST.format(time) : "—";
}
function seconds(ms: number) {
  return (ms / 1000).toFixed(2) + " s";
}
export function running(turn?: Turn) {
  return turn?.status === "queued" || turn?.status === "running";
}

function Cite({ event, inspect }: { event: Source; inspect: Inspect }) {
  return (
    <button
      className="ref"
      onClick={() => inspect(event)}
      aria-label={"Open " + event.id + " citation"}
    >
      {event.id}
    </button>
  );
}

export function Answer({ turn, inspect }: { turn: Turn; inspect: Inspect }) {
  const sources = new Map(turn.timeline.map((row) => [row.id, row]));
  // Render only the Markdown used in answers. Log text and links stay inert.
  function inline(text: string) {
    return text.split(/(\[E\d+\]|\*\*[^*\n]+\*\*)/g).map((part, i) => {
      if (part.startsWith("**") && part.endsWith("**"))
        return <strong key={i}>{part.slice(2, -2)}</strong>;
      const source = sources.get(part.slice(1, -1));
      return source && /^\[E\d+\]$/.test(part)
        ? <Cite key={i} event={source} inspect={inspect} />
        : part;
    });
  }
  const lines = turn.answer.split("\n");
  const blocks = [];
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i].trim();
    if (!line) continue;
    if (line.startsWith("### ")) {
      blocks.push(<h3 key={i}>{inline(line.slice(4))}</h3>);
    } else if (line.startsWith("- ")) {
      const items = [];
      const start = i;
      while (lines[i]?.trim().startsWith("- ")) {
        items.push(<li key={i}>{inline(lines[i].trim().slice(2))}</li>);
        i++;
      }
      blocks.push(<ul key={start}>{items}</ul>);
      i--;
    } else {
      blocks.push(<p key={i}>{inline(line)}</p>);
    }
  }
  return <div className="answer-text">{blocks}</div>;
}

export function Activity({ turn }: { turn: Turn }) {
  const active = running(turn);
  const [expanded, setExpanded] = useState<boolean | null>(null);
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [active]);
  const latest = turn.activity[turn.activity.length - 1];
  const open = expanded ?? active;
  const live =
    turn.status === "queued"
      ? "Investigation queued"
      : latest?.name === "Answer composer"
        ? turn.requested_model === "evidence-only"
          ? "Preparing cited evidence"
          : "Preparing the cited answer"
        : latest?.name === "Evidence Retriever"
          ? "Retrieving evidence"
          : "Investigation in progress";
  const start = Date.parse(turn.created_at ?? "");
  return (
    <section
      className={"activity-box " + (active ? "working" : "settled")}
      aria-label="Run activity"
    >
      {active && (
        <div className="live-status" role="status">
          <span className="pulse" />
          <b>{live}</b>
          {Number.isFinite(start) && (
            <span className="elapsed" aria-hidden="true">
              {Math.max(0, Math.floor((now - start) / 1000))} s elapsed
            </span>
          )}
        </div>
      )}
      <button
        className="activity-toggle"
        aria-expanded={open}
        onClick={() => setExpanded(!open)}
      >
        <span className="activity-icon" aria-hidden="true">
          {active ? "◌" : turn.status === "failed" ? "!" : "✓"}
        </span>
        Investigation steps{" "}
        <span className="activity-count">
          {turn.activity.length}{" "}
          {turn.activity.length === 1 ? "update" : "updates"}
        </span>
        <span className="chevron" aria-hidden="true">
          {open ? "▴" : "▾"}
        </span>
      </button>
      {open &&
        (turn.activity.length ? (
          <ol className="milestones">
            {turn.activity.map((a, i) => (
              <li key={i}>
                <span className="milestone-dot" />
                <div>
                  <strong>{a.name}</strong>
                  <p>{a.detail}</p>
                </div>
                {a.at && <time dateTime={a.at}>{clock(a.at)} IST</time>}
              </li>
            ))}
          </ol>
        ) : (
          <p className="waiting">Waiting for the first investigation update.</p>
        ))}
    </section>
  );
}

const eventLabels: Record<string, string> = {
  checkout_started: "Checkout received",
  score_requested: "Fraud score requested",
  pool_exhausted: "Pool exhausted",
  fraud_score_timeout: "Fraud score timed out",
  upstream_timeout: "Checkout timed out",
  config_applied: "Configuration applied",
};
function nodeTitle(e: Source) {
  return eventLabels[String(e.fields.event)] || e.message;
}

function Trace({
  incident,
  inspect,
}: {
  incident: Incident;
  inspect: Inspect;
}) {
  const first =
    incident.groups.find((group) =>
      group.events.some((e) => e === incident.trigger?.failure),
    ) || incident.groups[0];
  const [chosen, setChosen] = useState("");
  if (!first) return null;
  const keyFor = (g: Incident["groups"][number]) =>
    (g.events[0]?.dataset_id ?? "") + "/" + g.traceId;
  const group = incident.groups.find((g) => keyFor(g) === chosen) || first;
  const services = new Set(group.events.map((e) => e.service));
  return (
    <section className="trace-card" aria-label="Service trace">
      <div className="trace-heading">
        <div>
          <h3>Request path across services</h3>
          <span>
            {services.size} services · {group.events.length} events in time
            order · IST
          </span>
        </div>
        <label className="trace-control">Trace ID
        {incident.groups.length > 1 ? (
          <select
            value={keyFor(group)}
            aria-label="Select trace ID"
            onChange={(e) => setChosen(e.target.value)}
          >
            {incident.groups.map((g) => (
              <option key={keyFor(g)} value={keyFor(g)}>
                {g.traceId}
              </option>
            ))}
          </select>
        ) : (
          <code title="Shared trace ID">{group.traceId}</code>
        )}
        </label>
      </div>
      <div className="trace-viewport">
        <ol className="trace-nodes">
          {group.events.map((e) => {
            const isFailure = incident.trigger?.failure === e;
            const tone = isFailure
              ? "mechanism"
              : e.level === "ERROR"
                ? "error"
                : e.level === "WARN"
                  ? "warn"
                  : "info";
            return (
              <li key={e.event_id}>
                <button
                  className={"trace-node " + tone}
                  onClick={() => inspect(e)}
                  aria-label={
                    e.id +
                    " " +
                    e.service +
                    " " +
                    nodeTitle(e) +
                    " source line " +
                    e.line
                  }
                >
                  <span className="node-meta">
                    <time>{clock(e.timestamp)}</time>
                    <b>{e.id}</b>
                  </span>
                  <strong>{e.service}</strong>
                  <span>{nodeTitle(e)}</span>
                </button>
              </li>
            );
          })}
        </ol>
      </div>
    </section>
  );
}

function TraceId({ event, inspect }: { event: Source; inspect: Inspect }) {
  return (
    <button className="trace-id" onClick={() => inspect(event)}
      aria-label={`Open source for trace ID ${event.trace_id}, citation ${event.id}`}>
      <code>{event.trace_id}</code>
    </button>
  );
}

export function CitedTraces({ refs, inspect }: { refs: Source[]; inspect: Inspect }) {
  if (!refs.length) return <p className="trace-caption">Trace ID unavailable in these records.</p>;
  if (refs.length === 1) return (
    <p className="trace-caption">Trace ID <TraceId event={refs[0]} inspect={inspect} /></p>
  );
  return (
    <details className="cited-traces">
      <summary>Trace IDs in the cited logs ({refs.length})</summary>
      <ul>{refs.map((e) => <li key={e.id}><TraceId event={e} inspect={inspect} /> · {e.service} · {e.id}</li>)}</ul>
    </details>
  );
}

export function Trigger({
  chain,
  inspect,
}: {
  chain: NonNullable<Incident["trigger"]>;
  inspect: Inspect;
}) {
  const { change, failure, timeout, gateway } = chain;
  const elapsed = Math.round((Date.parse(failure.timestamp) - Date.parse(change.timestamp)) / 1000);
  const minutes = Math.floor(elapsed / 60);
  const interval = minutes ? `${minutes} min ${elapsed % 60} s` : `${elapsed} s`;
  const steps = [
    { event: failure, label: "First observed failure", detail: `The fraud connection pool was exhausted at its limit of ${failure.fields.pool_max}.` },
    { event: timeout, label: "Payment processing", detail: "The payment service timed out waiting for the fraud score." },
    { event: gateway, label: "Checkout response", detail: `The gateway returned HTTP ${gateway.fields.status} to the caller.` },
  ];
  return (
    <section className="finding-card" aria-label="Payment failure summary">
      <div className="finding-label">Payment trace ID <TraceId event={failure} inspect={inspect} /></div>
      <h3>Checkout returned HTTP {String(gateway.fields.status)} after fraud scoring timed out.</h3>
      <ol className="failure-steps">
        {steps.map(({event, label, detail}) => (
          <li key={event.id}>
            <time dateTime={event.timestamp}>{clock(event.timestamp)} IST</time>
            <div><strong>{label}</strong><span>{event.service}</span><p>{detail} <Cite event={event} inspect={inspect} /></p></div>
          </li>
        ))}
      </ol>
      <div className="change-context">
        <h4>Why the pool change is a likely trigger</h4>
        <p>At {clock(change.timestamp)} IST, {change.service} lowered the {String(change.fields.target)} pool limit
          from {String(change.fields.previous)} to {String(change.fields.current)} <Cite event={change} inspect={inspect} />.
          {" "}{interval} later, that service reported exhaustion at the new limit <Cite event={failure} inspect={inspect} />.</p>
        {change.trace_id && change.trace_id !== failure.trace_id && (
          <p className="trace-caption">Separate configuration trace ID <TraceId event={change} inspect={inspect} /></p>
        )}
      </div>
    </section>
  );
}

function Timeline({ rows, inspect }: { rows: Source[]; inspect: Inspect }) {
  return (
    <div className="timeline compact-timeline">
      {rows.map((e) => (
        <button
          key={e.event_id}
          onClick={() => inspect(e)}
          aria-label={e.id + " " + e.service + " source line " + e.line}
        >
          <code>{clock(e.timestamp)}</code>
          <b>{e.service}</b>
          <span>{e.message}</span>
          <em>{e.id}</em>
        </button>
      ))}
    </div>
  );
}

export function isCauseQuestion(turn: Turn) {
  return turn.status === "completed" && turn.timeline.length > 0 &&
    /\b(why|cause|caused|failure|failures|what happened|investigate)\b/i.test(turn.question) &&
    !/insufficient evidence|does not establish an answer/i.test(turn.answer);
}

export function InvestigationTurn({
  turn,
  inspect,
}: {
  turn: Turn;
  inspect: Inspect;
}) {
  const incident = useMemo(
    () => deriveIncident(turn.timeline),
    [turn.timeline],
  );
  const completed = turn.status === "completed";
  // A team assessment can carry counter-evidence or decline a lead. Keep its own verdict.
  const local =
    turn.timeline.length > 0 &&
    turn.timeline.every((e) => e.dataset_id?.startsWith("snapshot-"));
  const validMetrics = incident.impact.filter(
    (e) =>
      Number.isFinite(e.fields.baseline_pct) &&
      Number.isFinite(e.fields.observed_pct),
  );
  const showTrigger = local && isCauseQuestion(turn) && incident.trigger;
  return (
    <article className="turn" data-turn-id={turn.id}>
      <div className="user">{turn.question}</div>
      <Activity turn={turn} />
      {turn.error && (
        <p className="run-error" role="alert">
          {turn.error}
        </p>
      )}
      {completed && (
        <>
          <div className="run-metrics">
            {turn.model_label && <b>{turn.model_label}</b>}
            {turn.model_ms != null && (
              <span>{!local && turn.model_label?.includes("Gemini") ? "Assessment" : "Model call"} {seconds(turn.model_ms)}</span>
            )}
            {turn.elapsed_ms != null && (
              <span>Total {seconds(turn.elapsed_ms)}</span>
            )}
          </div>
          {showTrigger && incident.trigger ? (
            <Trigger chain={incident.trigger} inspect={inspect} />
          ) : (
            <section className="response-card">
              <h3>
                {turn.timeline.length
                  ? turn.answer.startsWith("Investigation hypothesis")
                    ? "Investigation hypothesis"
                    : "Investigation result"
                  : "Evidence gap or scope check"}
              </h3>
              <Answer turn={turn} inspect={inspect} />
              {turn.timeline.length > 0 && <CitedTraces refs={incident.traceRefs} inspect={inspect} />}
            </section>
          )}
          <Trace incident={incident} inspect={inspect} />
          {validMetrics.length > 0 && (
            <section className="impact-strip" aria-label="Service metrics">
              {validMetrics.map((e) => (
                <button
                  key={e.event_id}
                  onClick={() => inspect(e)}
                  aria-label={"Open " + e.id + " " + e.message}
                >
                  <span>{e.message}</span>
                  <b>
                    {String(e.fields.baseline_pct)}% <i>→</i>{" "}
                    {String(e.fields.observed_pct)}%
                  </b>
                  <em>{e.id}</em>
                </button>
              ))}
            </section>
          )}
          {turn.timeline.length > 0 &&
            (incident.groups.length > 0 ? (
              <details className="evidence-disclosure">
                <summary>
                  All cited logs <small>{turn.timeline.length} events</small>
                </summary>
                <Timeline rows={turn.timeline} inspect={inspect} />
              </details>
            ) : (
              <Timeline rows={turn.timeline} inspect={inspect} />
            ))}
          {showTrigger && (
            <details className="evidence-disclosure">
              <summary>
                {turn.model_ms == null ? "Original answer" : "Model response"}
              </summary>
              <Answer turn={turn} inspect={inspect} />
            </details>
          )}
        </>
      )}
      {turn.status === "failed" && turn.timeline.length > 0 && (
        <details className="evidence-disclosure">
          <summary>Evidence retrieved before the failure</summary>
          <Timeline rows={turn.timeline} inspect={inspect} />
        </details>
      )}
    </article>
  );
}
