import { useEffect, useState, type CSSProperties } from "react";
import {
  deriveIncident, requestStep, requestOutcome,
  type Source,
  type TraceGroup,
} from "./incidentEvidence";
import { Activity, Answer, running, type Turn } from "./InvestigationTurn";
import { api } from "./sessionNavigation";
import { Icon, Mark } from "./Visuals";

import { RunbookReview, type Proposal, type Review, type ReviewProps } from "./RunbookReview";

export type Result = Turn & {
  customer_draft?: string;
  proposal?: Proposal;
  review?: Review;
  hypotheses?: {
    summary: string;
    support: string[];
    impact: string[];
    counter: string[];
  }[];
  unknowns?: string[];
  coverage?: { warnings?: string[] };
};
export type Citation = { turn: Turn; event: Source };
const time = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Kolkata",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
});
export const clock = (e: Source) => time.format(new Date(e.timestamp));
export const label = (e: Source) => e.service + " · L" + e.line;
type Inspect = (e: Source) => void;
const tones = {
  payment: "var(--payment,#608e83)",
  timeout: "var(--timeout,#be7157)",
  warn: "var(--warning,#b49255)",
};
function Impact({ records, inspect }: { records: Source[]; inspect: Inspect }) {
  if (!records.length) return null;
  const times = [...new Set(records.map((e) => clock(e).slice(0, 5)))];
  return (
    <figure className="impactPanel">
      <figcaption className="boxHead">
        <b>Customer impact</b>
        <small>
          {times.length === 1 ? times[0] + " IST" : "Observed vs baseline"}
        </small>
      </figcaption>
      {records.map((e) => {
        const { baseline_pct: base, observed_pct: value, event } = e.fields;
        const payment = event === "payment_success_rate";
        return (
          <button
            key={e.event_id}
            className={payment ? "meter payment" : "meter timeout"}
            onClick={() => inspect(e)}
          >
            <span className="meterLabel">
              {payment
                ? "Payment success"
                : event === "gateway_504_spike"
                  ? "Gateway timeouts"
                  : e.message}
              <Icon name="open" />
            </span>
            <span className="measure">
              <b>{String(value)}%</b> from {String(base)}%
            </span>
            <span
              className="stripes"
              style={
                {
                  "--start": base + "%",
                  "--value": value + "%",
                  "--tone": payment ? tones.payment : tones.timeout,
                } as CSSProperties
              }
            >
              <i />
              <em />
            </span>
          </button>
        );
      })}
    </figure>
  );
}

function Trace({ groups, inspect, sid, tid }: {
  groups: TraceGroup[];
  inspect: Inspect;
  sid: string;
  tid: string;
}) {
  const [index, setIndex] = useState(0);
  const group = groups[index];
  const seed = group.events[0].event_id;
  const path = `sessions/${sid}/turns/${tid}/trace?event_id=${encodeURIComponent(seed)}`;
  return (
    <section className="journey" aria-label="Request journey">
      <div className="boxHead">
        <span><Icon name="branch" />Trace ID</span>
        {groups.length === 1 ? (
          <code>{group.traceId}</code>
        ) : (
          <select aria-label="Trace ID" className="traceChoice" value={index}
            onChange={(e) => setIndex(Number(e.target.value))}>
            {groups.map((g, i) => (
              <option key={g.events[0].event_id} value={i}>{g.traceId}</option>
            ))}
          </select>
        )}
        {groups.length > 1 && <small>{index + 1} of {groups.length}</small>}
      </div>
      <RequestSteps key={path} path={path} group={group} inspect={inspect} />
    </section>
  );
}

function RequestSteps({ path, group, inspect }: {
  path: string;
  group: TraceGroup;
  inspect: Inspect;
}) {
  const [loaded, setLoaded] = useState<Source[] | null>();
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const request = new AbortController();
    api<{events: Source[]}>(path, {signal: request.signal}).then(({events}) => {
      if (!request.signal.aborted) setLoaded(events.length ? events : null);
    }).catch(() => {
      if (!request.signal.aborted) setLoaded(null);
    });
    return () => request.abort();
  }, [path, attempt]);

  if (loaded === undefined) return <p role="status" className="muted">Loading request events…</p>;
  const events = loaded ?? group.events;
  const elapsed = Date.parse(events[events.length - 1].timestamp) - Date.parse(events[0].timestamp);
  const services = new Set(events.map(e => e.service)).size;
  return (
    <>
      {loaded ? <h3>{requestOutcome(events)}</h3> : (
        <div role="status" className="journeyError">
          Couldn’t load the full trace. Showing only events in this answer.
          <button onClick={() => { setLoaded(undefined); setAttempt(attempt + 1); }}>Try again</button>
        </div>
      )}
      <div className="journeyStats">
        {events.length} {events.length === 1 ? "event" : "events"} · {services} {services === 1 ? "service" : "services"}
        {events.length > 1 && ` · ${elapsed < 1000 ? elapsed + " ms" : elapsed / 1000 + " s"} from first to last event`} · IST
      </div>
      <ol className="eventScroll requestSteps" aria-label="Request events in time order" tabIndex={0}>
        {events.map(e => (
          <li key={e.event_id} data-level={e.level}>
            <button className="requestStep" onClick={() => inspect(e)}>
              <time className="mono" dateTime={e.timestamp}>
                {clock(e)}.{String(new Date(e.timestamp).getMilliseconds()).padStart(3, "0")}
              </time>
              <span className="eventStatus" role="img" aria-label={e.level} title={e.level}>
                <Icon name={e.level === "ERROR" ? "fail" : e.level === "WARN" ? "alert" : "info"} />
              </span>
              <span className="serviceName">{e.service}</span>
              <span className="stepLabel">{requestStep(e)}</span>
              <Icon name="open" />
            </button>
          </li>
        ))}
      </ol>
    </>
  );
}

function Rows({
  rows,
  inspect,
  logs = false,
}: {
  rows: Source[];
  inspect: Inspect;
  logs?: boolean;
}) {
  return (
    <div
      className={logs ? "eventScroll logRows" : "eventScroll"}
      role="region"
      aria-label={logs ? "All log lines" : "Timeline events"}
      tabIndex={0}
    >
      {rows.map((e) => (
        <button
          key={e.event_id}
          className={logs ? "logRow" : "event"}
          onClick={() => inspect(e)}
        >
          <time className="mono">{clock(e)}</time>
          {!logs && (
            <span className="eventStatus" role="img" aria-label={e.level} title={e.level}>
              <Icon name={e.level === "ERROR" ? "fail" : e.level === "WARN" ? "alert" : "info"} />
            </span>
          )}
          <span>
            <b>{e.message}</b>
            <br />
            <small>
              {e.id} · {label(e)}
              {logs ? " · " + e.level : ""}
            </small>
          </span>
          <Icon name="open" />
        </button>
      ))}
    </div>
  );
}

function Evidence({
  turn,
  inspect,
  scope,
  retry,
  review,
}: {
  review: ReviewProps;
  turn: Result;
  inspect: Inspect;
  scope: () => void;
  retry?: () => void;
}) {
  const { groups, impact, trigger } = deriveIncident(turn.timeline, true);
  const metrics = impact.filter((e) =>
    [e.fields.observed_pct, e.fields.baseline_pct].every(
      (n) => typeof n === "number" && n >= 0 && n <= 100,
    ),
  );
  const [pane, setPane] = useState(
    groups.length && /trace|across services/i.test(turn.question)
      ? "trace"
      : "timeline",
  );
  const notes = [...(turn.unknowns || []), ...(turn.coverage?.warnings || [])];
  const triggerRows = trigger && [
    trigger.change,
    trigger.failure,
    trigger.timeout,
    trigger.gateway,
  ];
  const cited = turn.timeline.filter((e) =>
    turn.answer.includes("[" + e.id + "]"),
  );
  const rows = /timeline|sequence of events|what happened next/i.test(turn.question)
    ? turn.timeline
    : triggerRows || (cited.length > 1 ? cited : turn.timeline);
  const lead = turn.hypotheses?.[0];
  const [headline, ...detail] = lead?.summary.split(/(?<=[.!?])\s+/) ?? [];
  const serviceCount = new Set(turn.timeline.map((e) => e.service)).size;
  const showImpact = /impact|outage|success rate|affect|customers?/i.test(turn.question);
  const change = turn.timeline.find(
    (e) =>
      e.fields.event === "config_applied" &&
      e.fields.previous != null &&
      e.fields.current != null,
  );
  // An intermediate error can recover. Show the cited customer failure first.
  function priority(group: TraceGroup) {
    if (
      group.events.some(
        (e) =>
          e.fields.event === "payment_completed" ||
          e.fields.event === "write_committed",
      )
    )
      return 0;
    if (group.events.some((e) => lead?.impact.includes(e.id))) return 3;
    if (
      group.events.some(
        (e) => e.service === "api-gateway" && Number(e.fields.status) >= 400,
      )
    )
      return 2;
    return Number(group.events.some((e) => e.level === "ERROR"));
  }
  const prioritized = groups.slice().sort((a, b) => priority(b) - priority(a));
  const [copied, setCopied] = useState("");
  const copyLabel = turn.customer_draft ? "Copy customer update" : "Copy answer";
  async function copy() {
    try {
      await navigator.clipboard.writeText(turn.customer_draft ?? turn.answer);
      setCopied("Copied");
    } catch {
      setCopied("Copy unavailable");
    }
    setTimeout(() => setCopied(""), 2000);
  }
  return (
    <div className="reply">
      <div className="lineTop">
        <Mark />
        <b>PayLoom</b>
        <small>
          {[
            turn.model_label,
            turn.elapsed_ms != null
              ? (turn.elapsed_ms / 1000).toFixed(1) + " s"
              : null,
          ]
            .filter(Boolean)
            .join(" · ")}
        </small>
        <div className="spacer" />
        {turn.answer && (
          <button aria-label={copyLabel} className="tiny" onClick={copy}>
            <Icon name="copy" />
            {copied || copyLabel}
          </button>
        )}
      </div>
      {!!turn.activity.length && <Activity turn={turn} />}
      <div className={turn.timeline.length ? "evidenceGrid" : ""}>
        <div className="finding">
          {showImpact && lead && metrics.length > 0 && (
            <>
              <div className="subhead">
                <Icon name="bars" />
                Measured impact
              </div>
              <h2>
                {metrics.map((e) => (
                  <button
                    key={e.id}
                    className="metricLink"
                    onClick={() => inspect(e)}
                  >
                    {e.message} · {String(e.fields.observed_pct)}%{" "}
                    <Icon name="open" />
                  </button>
                ))}
              </h2>
            </>
          )}
          {lead ? (
            <>
              <div className="subhead">
                <Icon name="crosshair" />
                {turn.proposal ? "Investigation finding" : "Investigation hypothesis"}
              </div>
              {showImpact && metrics.length ? (
                <p>{lead.summary}</p>
              ) : (
                <>
                  <h2>{headline}</h2>
                  {detail.length > 0 && <p>{detail.join(" ")}</p>}
                </>
              )}
              <details className="references">
                <summary>
                  {cited.length} cited lines
                  {lead.counter.length > 0 ? " including counter-evidence" : ""}
                </summary>
                {(
                  [
                    ["Supporting evidence", lead.support],
                    ["Impact", lead.impact],
                    ["Counter-evidence", lead.counter],
                  ] as const
                ).map(
                  ([name, ids]) =>
                    ids.length > 0 && (
                      <div key={name}>
                        <p>{name}</p>
                        <div className="refs">
                          {ids
                            .map((id) => turn.timeline.find((e) => e.id === id))
                            .map(
                              (e) =>
                                e && (
                                  <button
                                    key={e.id}
                                    className="cite"
                                    onClick={() => inspect(e)}
                                  >
                                    {e.id} · {label(e)}
                                  </button>
                                ),
                            )}
                        </div>
                      </div>
                    ),
                )}
              </details>
            </>
          ) : (
            <Answer turn={turn} inspect={inspect} />
          )}
          {change && /chang|config|deploy/i.test(turn.question) && (
            <button className="diff" onClick={() => inspect(change)}>
              <span>
                {String(change.fields.setting || "Previous")}
                <b>{String(change.fields.previous)}</b>
              </span>
              <Icon name="arrow" />
              <span>
                {clock(change)} IST<b>{String(change.fields.current)}</b>
              </span>
            </button>
          )}
          {turn.proposal && <RunbookReview proposal={turn.proposal} tid={turn.id} review={review} />}
          {turn.error && (
            <p role="alert">
              {turn.error}{" "}
              {retry && (
                <button className="tiny" onClick={retry}>
                  <Icon name="retry" />
                  Retry
                </button>
              )}
            </p>
          )}
        </div>
        {turn.timeline.length > 0 && (
          <>
            <aside className="insights">
              <Impact records={metrics} inspect={inspect} />
              <div className="recommend">
                <div className="subhead">
                  <Icon name="data" />
                  Evidence
                </div>
                <h3>
                  {turn.timeline.length} log{" "}
                  {turn.timeline.length === 1 ? "line" : "lines"}
                </h3>
                <div className="bookMeta">
                  {serviceCount} {serviceCount === 1 ? "service" : "services"} ·{" "}
                  {clock(turn.timeline[0])}
                  {clock(turn.timeline[0]) !==
                  clock(turn.timeline[turn.timeline.length - 1])
                    ? "–" + clock(turn.timeline[turn.timeline.length - 1])
                    : ""}{" "}
                  IST
                </div>
              </div>
            </aside>
            <div className="evidenceBody">
              <div className="evidencePane">
                <div className="tabRow">
                  {[
                    "timeline",
                    ...(groups.length ? ["trace"] : []),
                    "logs",
                  ].map((k) => (
                    <button
                      key={k}
                      className="evidenceTab"
                      aria-pressed={pane === k}
                      onClick={() => setPane(k)}
                    >
                      {k === "timeline" ? (
                        "Timeline"
                      ) : k === "trace" ? (
                        "Request trace"
                      ) : (
                        <>
                          All logs <sup>{turn.timeline.length}</sup>
                        </>
                      )}
                    </button>
                  ))}
                  <div className="spacer" />
                  <button
                    className="scopeAction"
                    aria-label="Search scope"
                    onClick={scope}
                  >
                    <Icon name="info" />
                    <span>Scope</span>
                  </button>
                </div>
                {pane === "timeline" && rows.length < turn.timeline.length && (
                  <p className="muted">Showing {rows.length} key events. Open All logs to see all {turn.timeline.length} lines in order.</p>
                )}
                {pane === "trace" ? (
                  <Trace groups={prioritized} inspect={inspect} sid={review.sid} tid={turn.id} />
                ) : (
                  <Rows
                    key={pane}
                    rows={pane === "logs" ? turn.timeline : rows}
                    logs={pane === "logs"}
                    inspect={inspect}
                  />
                )}
              </div>
              {notes.map((n, i) => (
                <div className="uncertain" key={i}>
                  <Icon name="info" />
                  {n}
                </div>
              ))}
            </div>
          </>
        )}
      </div>
    </div>
  );
}

export function ChatTurn({
  turn,
  open,
  scope,
  retry,
  review,
}: {
  review: ReviewProps;
  turn: Result;
  open: (c: Citation) => void;
  scope: () => void;
  retry?: () => void;
}) {
  return (
    <article className={"turn" + (turn.timeline.length ? " incidentTurn" : "")}>
      <div className="user">{turn.question}</div>
      {running(turn) ? (
        <Activity turn={turn} />
      ) : (
        <Evidence
          review={review}
          retry={retry}
          turn={turn}
          inspect={(event) => open({ event, turn })}
          scope={scope}
        />
      )}
    </article>
  );
}
