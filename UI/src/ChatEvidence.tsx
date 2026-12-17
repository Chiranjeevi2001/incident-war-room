import { useState, type CSSProperties } from "react";
import {
  deriveIncident,
  type Source,
  type TraceGroup,
} from "./incidentEvidence";
import { Activity, Answer, running, type Turn } from "./InvestigationTurn";
import { Icon, Mark } from "./Visuals";

import { RunbookReview, type Proposal, type Review, type ReviewProps } from "./RunbookReview";

export type Result = Turn & {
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
const tone = (e: Source) =>
  e.level === "ERROR"
    ? tones.timeout
    : e.level === "WARN"
      ? tones.warn
      : tones.payment;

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

function Trace({
  groups,
  inspect,
}: {
  groups: TraceGroup[];
  inspect: Inspect;
}) {
  const [index, setIndex] = useState(0);
  const { traceId, events } = groups[index];
  const start = Date.parse(events[0].timestamp);
  const duration = Math.max(
    1,
    Date.parse(events[events.length - 1].timestamp) - start,
  );
  return (
    <figure className="box">
      <figcaption className="boxHead">
        <b>Request trace</b>
        {groups.length === 1 ? (
          <code>{traceId}</code>
        ) : (
          <select
            aria-label="Trace ID"
            className="traceChoice"
            value={index}
            onChange={(e) => setIndex(Number(e.target.value))}
          >
            {groups.map((group, i) => (
              <option key={group.traceId} value={i}>
                {group.traceId}
              </option>
            ))}
          </select>
        )}
      </figcaption>
      <div className="axis">
        <span>0 s</span>
        <span>{duration / 1000} s</span>
      </div>
      {[...new Set(events.map((e) => e.service))].map((service) => {
        const rows = events.filter((e) => e.service === service);
        const last = rows[rows.length - 1];
        const end = Date.parse(last.timestamp) - start;
        const wait = last.fields.waited_ms;
        const begin =
          rows.length === 1 && typeof wait === "number"
            ? Math.max(0, end - wait)
            : Date.parse(rows[0].timestamp) - start;
        return (
          <button
            className="spanBar"
            key={service}
            onClick={() => inspect(last)}
          >
            {service}
            <span>
              <i
                style={
                  {
                    "--start": (begin / duration) * 100 + "%",
                    "--value": ((end - begin) / duration) * 100 + "%",
                    "--tone": tone(last),
                    minWidth: 2,
                  } as CSSProperties
                }
              />
            </span>
            <small>
              {end === begin ? "event" : (end - begin) / 1000 + " s"}
            </small>
          </button>
        );
      })}
      <p className="muted">
        Bars span recorded events or a measured wait. A point marks a single
        event.
      </p>
      <Rows rows={events} inspect={inspect} />
    </figure>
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
    <div className={logs ? "logRows" : "box"}>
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
  const { groups, impact, trigger } = deriveIncident(turn.timeline);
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
          e.fields.event === "authorized",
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
  async function copy() {
    try {
      await navigator.clipboard.writeText(turn.answer);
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
          <button aria-label="Copy answer" className="tiny" onClick={copy}>
            <Icon name="copy" />
            {copied || "Copy answer"}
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
                <h2>{lead.summary}</h2>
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
                {showImpact && !metrics.length && (
                  <p className="muted">No measured rates in this answer.</p>
                )}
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
                  <p className="muted">Showing {rows.length} key events. Open All logs for all {turn.timeline.length} retrieved lines in time order.</p>
                )}
                {pane === "trace" ? (
                  <Trace groups={prioritized} inspect={inspect} />
                ) : (
                  <Rows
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
