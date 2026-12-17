import { useEffect, useState, type ReactNode } from "react";
import { api, errorMessage, HttpError, investigationPath } from "./sessionNavigation";
import { Icon } from "./Visuals";
import { DailyUploadHistory } from "./DailyUploadHistory";
import { ProactiveOverview } from "./ProactiveOverview";
import "./proactiveWorkspace.css";

type Evidence = {
  service: string;
  event_id: string;
  timestamp: string;
  message: string;
  trace_id?: string;
  object_key?: string;
  line?: number;
  values?: Record<string, number>;
};
type DetectorWindow = {
  dataset_id: string;
  measurement_status: string;
  service: string;
  start: string;
  end: string;
  features: Record<string, number>;
  coverage: string;
  rule: "flagged" | "clear" | "unknown";
  rule_families: string[];
  shadow: {
    verdict: "flagged" | "normal" | "unavailable";
    score: number | null;
    model?: string;
    reason?: string;
  };
};
type ReuseReason = "new_case" | "same_signal" | "same_episode";
type ReuseObservation = { dataset_id: string; reason: ReuseReason };
const reuseLabels: Record<ReuseReason, string> = {
  new_case: "Opened here",
  same_signal: "Same source signal",
  same_episode: "Related signal in the same incident",
};
type ProactiveCase = {
  reuse?: { reused_snapshot_count: number; observations: ReuseObservation[] };
  dataset_id: string;
  id: string;
  family: string;
  service: string;
  services?: string[];
  start: string;
  summary: string;
  status: string;
  investigation_id?: string;
  detail_url?: string;
  evidence: Evidence[];
  recoveries?: Evidence[];
  mode: string;
  ingested_at?: string;
  ready_at?: string;
  queued_at?: string;
  dispatched_at?: string;
  first_finding_at?: string;
  review_at?: string;
  investigation_status?: string;
};
export type Inbox = {
  available: boolean;
  mode: string;
  windows: DetectorWindow[];
  window_total: number;
  rules_flagged: number;
  shadow_flagged: number;
  cases: ProactiveCase[];
};
const pageSize = 25;
const label = (name: string) => name.replace(/[_-]/g, " ");
const dateFormat = new Intl.DateTimeFormat(undefined, {
  month: "short",
  day: "numeric",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
  timeZoneName: "shortOffset",
});
function Stamp({ value }: { value?: string }) {
  const ms = value ? Date.parse(value) : NaN;
  return Number.isFinite(ms) ? (
    <time dateTime={value}>{dateFormat.format(ms)}</time>
  ) : (
    <>Unrecorded</>
  );
}
const ruleLabels = {
  flagged: "Spike",
  clear: "No rule breach",
  unknown: "Insufficient measurements",
};
const shadowLabels = {
  flagged: "Flagged",
  normal: "Normal",
  unavailable: "Unavailable",
};
const featureLabels: Record<string, string> = {
  event_count: "Events",
  warn_count: "Warnings",
  error_count: "Errors",
  request_count: "Request starts",
  gateway_504_pct: "Gateway HTTP 504 (%)",
  payment_success_pct: "Payment success (%)",
  p95_ms: "p95 latency (ms)",
  worker_utilization: "Worker utilization",
  traffic_rps: "Requests per second",
};
function Events({ events, title }: { events: Evidence[]; title: string }) {
  return (
    <section className="caseEvents">
      <h3>{title}</h3>
      {events.length === 0 && (
        <p className="pro-muted">No source records available.</p>
      )}
      {events.map((event) => (
        <details key={event.event_id} className="sourceEvent">
          <summary>
            <div>
              <strong>{event.message}</strong>
              <small>
                {event.service} · <Stamp value={event.timestamp} />
              </small>
            </div>
          </summary>
          <dl className="eventMeta">
            <dt>Source event</dt>
            <dd>
              <code>{event.event_id}</code>
            </dd>
            {event.trace_id && (
              <>
                <dt>Request trace</dt>
                <dd>
                  <code>{event.trace_id}</code>
                </dd>
              </>
            )}
            {event.object_key && (
              <>
                <dt>Source object</dt>
                <dd>
                  <code>
                    {event.object_key}
                    {event.line != null ? " · line " + event.line : ""}
                  </code>
                </dd>
              </>
            )}
            {Object.entries(event.values || {}).map(([name, value]) => (
              <div className="metaPair" key={name}>
                <dt>{label(name)}</dt>
                <dd>{value}</dd>
              </div>
            ))}
          </dl>
        </details>
      ))}
    </section>
  );
}
function WindowRow({ row }: { row: DetectorWindow }) {
  const { shadow, features } = row;
  return (
    <tr>
      <td>
        <strong>{row.service}</strong>
        <small>
          <Stamp value={row.start} />
        </small>
      </td>
      <td>
        <span className={"verdict " + row.rule}>{ruleLabels[row.rule]}</span>
        <small>{row.rule_families.map(label).join(", ")}</small>
      </td>
      <td>
        <span className={"verdict " + shadow.verdict}>
          {shadowLabels[shadow.verdict]}
        </span>
        {shadow.score != null && <small>Score {shadow.score.toFixed(3)}</small>}
        {shadow.reason && <small>{label(shadow.reason)}</small>}
      </td>
      <td>
        <details>
          <summary>Measurements</summary>
          <dl className="windowFacts">
            <dt>Coverage</dt>
            <dd>{row.coverage}</dd>
            <dt>Monitor readings</dt>
            <dd>{row.measurement_status}</dd>
            <dt>Snapshot</dt>
            <dd>
              <code>{row.dataset_id}</code>
            </dd>
            {Object.entries(features).map(([key, value]) => (
              <div className="metaPair" key={key}>
                <dt>{featureLabels[key] || label(key)}</dt>
                <dd>
                  {key === "worker_utilization"
                    ? (value * 100).toFixed(1) + "%"
                    : value}
                </dd>
              </div>
            ))}
            {shadow.model && (
              <>
                <dt>Shadow model</dt>
                <dd>{shadow.model}</dd>
              </>
            )}
          </dl>
        </details>
      </td>
    </tr>
  );
}
function DetectorWindows() {
  const [data, setData] = useState<Inbox>();
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [revision, refresh] = useState(0);
  const [rule, setRule] = useState("");
  const [shadow, setShadow] = useState("");
  const [offset, setOffset] = useState(0);
  const [range, setRange] = useState({ start: "", end: "" });
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const invalidRange = !!(from && to && from >= to);
  useEffect(() => {
    const controller = new AbortController();
    let timer: number | undefined;
    const params = new URLSearchParams({
      limit: String(pageSize),
      offset: String(offset),
    });
    if (rule) params.set("rule", rule);
    if (shadow) params.set("shadow", shadow);
    if (range.start) params.set("start", range.start);
    if (range.end) params.set("end", range.end);
    async function load() {
      try {
        const result = await api<Inbox>("proactive?" + params, {
          signal: controller.signal,
        });
        if (!controller.signal.aborted) {
          setData(result);
          setError("");
          setLoading(false);
        }
      } catch (e) {
        if (!controller.signal.aborted) setError(errorMessage(e));
      }
      if (!controller.signal.aborted) timer = window.setTimeout(load, 15000);
    }
    setLoading(true);
    setError("");
    void load();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [offset, rule, shadow, range, revision]);
  if (error) return <p className="proNotice" role="alert">{error} <button onClick={() => refresh(n => n + 1)}>Retry</button></p>;
  if (!data) return <p className="pro-empty" role="status">Loading detector windows…</p>;
  return (
            <>
              <div className="windowFilters">
                <label>
                  Rule verdict
                  <select
                    value={rule}
                    onChange={(e) => {
                      setRule(e.target.value);
                      setOffset(0);
                    }}
                  >
                    <option value="">All verdicts</option>
                    <option value="flagged">Spike</option>
                    <option value="clear">No rule breach</option>
                    <option value="unknown">Insufficient measurements</option>
                  </select>
                </label>
                <label>
                  Shadow verdict
                  <select
                    value={shadow}
                    onChange={(e) => {
                      setShadow(e.target.value);
                      setOffset(0);
                    }}
                  >
                    <option value="">All verdicts</option>
                    <option value="flagged">Flagged</option>
                    <option value="normal">Normal</option>
                    <option value="unavailable">Unavailable</option>
                  </select>
                </label>
                <details className="timeFilters">
                  <summary>Event time range</summary>
                  <form
                    onSubmit={(e) => {
                      e.preventDefault();
                      if (invalidRange) return;
                      setRange({
                        start: from ? new Date(from).toISOString() : "",
                        end: to ? new Date(to).toISOString() : "",
                      });
                      setOffset(0);
                    }}
                  >
                    <label>
                      From (local time)
                      <input
                        type="datetime-local"
                        value={from}
                        onChange={(e) => setFrom(e.target.value)}
                      />
                    </label>
                    <label>
                      Until (local time)
                      <input
                        type="datetime-local"
                        value={to}
                        onChange={(e) => setTo(e.target.value)}
                      />
                    </label>
                    {invalidRange && (
                      <p role="alert">Choose an end after the start.</p>
                    )}
                    <button disabled={invalidRange}>Apply</button>
                    <button
                      type="button"
                      onClick={() => {
                        setFrom("");
                        setTo("");
                        setRange({ start: "", end: "" });
                        setOffset(0);
                      }}
                    >
                      Clear
                    </button>
                  </form>
                </details>
              </div>
              {(range.start || range.end) && (
                <p className="pro-muted">
                  Event time filter ·{" "}
                  {range.start ? <Stamp value={range.start} /> : "Earliest"} to{" "}
                  {range.end ? <Stamp value={range.end} /> : "Latest"}
                </p>
              )}
              {!loading && (
                <div className="verdictSummary" aria-label="Comparison totals">
                  <span>
                    Rule spikes <strong>{data.rules_flagged}</strong>
                  </span>
                  <span>
                    Shadow flags <strong>{data.shadow_flagged}</strong>
                  </span>
                  <span>
                    Matching windows <strong>{data.window_total}</strong>
                  </span>
                </div>
              )}
              <div className="windowScroll">
                <table className="windowTable" aria-busy={loading}>
                  <thead>
                    <tr>
                      <th>Service / event time</th>
                      <th>Numeric rule</th>
                      <th>One-Class SVM · shadow</th>
                      <th>Inputs</th>
                    </tr>
                  </thead>
                  <tbody>
                    {!loading &&
                      data.windows.map((row) => (
                        <WindowRow
                          key={row.dataset_id + row.service + row.start}
                          row={row}
                        />
                      ))}
                  </tbody>
                </table>
              </div>
              {loading && !error && (
                <p className="pro-empty" role="status">
                  Updating windows…
                </p>
              )}
              {!loading && !data.windows.length && (
                <p className="pro-empty">No windows match these filters.</p>
              )}
              <div className="windowPager">
                <span>
                  {loading
                    ? "Fetching windows"
                    : data.window_total
                      ? offset +
                        1 +
                        "–" +
                        (offset + data.windows.length) +
                        " of " +
                        data.window_total +
                        " windows"
                      : "0 windows"}
                </span>
                <button
                  aria-label="Previous windows"
                  disabled={loading || !offset}
                  onClick={() => setOffset((n) => Math.max(0, n - pageSize))}
                >
                  <Icon name="back" />
                </button>
                <button
                  aria-label="Next windows"
                  disabled={
                    loading || offset + data.windows.length >= data.window_total
                  }
                  onClick={() => setOffset((n) => n + pageSize)}
                >
                  <Icon name="arrow" />
                </button>
              </div>
            </>
  );
}

export type ProactiveTab = "runs" | "chats" | "review" | "reports";
type NavigationEntry = { id: string; title: string; fullTitle: string; status: string; href: string };
export type ProactiveNavigation = {
  loaded: boolean;
  chats: NavigationEntry[];
  incidents: NavigationEntry[];
  pendingReviews: number;
  reports?: NavigationEntry[];
};
const tabTitles = { runs: "Incidents", chats: "Chats", review: "Review", reports: "Final reports" };
const reviewTitles: Record<string, string> = {
  awaiting_remediation_review: "Remediation review",
  awaiting_report_review: "Final report review",
  awaiting_edit_confirmation: "Report edit confirmation",
  awaiting_clarification: "Clarification",
  awaiting_solution: "Runbook gap",
  awaiting_runbook_approval: "Runbook publication",
  awaiting_followup_consent: "Follow-up consent",
};
type Turn = {
  turn_id: string;
  sequence: number;
  status: string;
  question: string;
  created_at?: string;
  snapshot: {
    answer_kind?: string;
    hypotheses?: { summary: string; supporting_event_ids: string[] }[];
    remediation?: { id: string; title: string };
    review?: { decision: string };
    report?: { text: string; cited_event_ids: string[] };
    report_review?: { decision: string };
  };
};
function casePath(tab: ProactiveTab, id?: string) {
  const suffix = tab === "runs" ? "" : "?tab=" + tab;
  return "#/proactive" + (id ? "/" + encodeURIComponent(id) : "") + suffix;
}
function graphPath(item: ProactiveCase, tab: ProactiveTab, turn?: Turn, report = false) {
  if (!item.investigation_id || !item.detail_url) return;
  let target: URL;
  try {
    target = new URL(item.detail_url, location.origin);
  } catch {
    return;
  }
  if (target.origin !== location.origin || target.pathname !== "/v1.html" ||
      target.searchParams.get("investigation") !== item.investigation_id) return;
  return investigationPath(item.investigation_id, item.id, tab, turn?.turn_id, report);
}
export function caseNavigation(source?: Pick<Inbox, "available" | "cases">): ProactiveNavigation {
  const cases = source?.available ? source.cases : [];
  return {
    loaded: !!source?.available,
    chats: navigationEntries(cases.filter(item => item.investigation_id), "chats"),
    incidents: navigationEntries(cases, "runs"),
    pendingReviews: cases.filter(item => reviewTitles[statusOf(item)]).length,
  };
}
const statusOf = (item: ProactiveCase) => item.investigation_status || item.status;
function shortTitle(item: ProactiveCase) {
  if (item.family === "checkout_latency") return "Checkout latency";
  if (item.family === "checkout_availability") return "Checkout availability";
  return item.summary.length > 64 ? item.summary.slice(0, 61).trimEnd() + "…" : item.summary;
}
function navigationEntries(cases: ProactiveCase[], tab: ProactiveTab): NavigationEntry[] {
  const totals = new Map<string, number>();
  for (const item of cases) {
    const title = shortTitle(item);
    totals.set(title, (totals.get(title) || 0) + 1);
  }
  return cases.map(item => navEntry(item, tab, (totals.get(shortTitle(item)) || 0) > 1));
}
function navEntry(item: ProactiveCase, tab: ProactiveTab, repeated = false): NavigationEntry {
  const start = Date.parse(item.start);
  const time = Number.isFinite(start) ? logDate.format(start) + " · " + logClock.format(start) + " IST" : "";
  return {
    id: item.id,
    href: casePath(tab, item.id),
    title: repeated ? shortTitle(item) + " · " + (time || item.id) : shortTitle(item),
    fullTitle: [item.summary, time].filter(Boolean).join(" · "),
    status: reviewTitles[statusOf(item)] || label(statusOf(item)),
  };
}
const plural = (count: number, word: string) => count + " " + word + (count === 1 ? "" : "s");

// Only a receipt's complete fingerprint selects a replay label and exact source interval.
// Generic snapshots have detector-window bounds, which can extend beyond coverage.
const octoberReplay: Record<string, [string, string, string]> = {
  "3625587fce91f19d2eb33ad9802a9afdc2dcdef7371aaf5227a229b6d0d16665":
    ["Previously investigated logs", "2026-10-14T02:06:00+05:30", "2026-10-14T02:08:00+05:30"],
  a30f43f1751543e05b8926cfda40aedbfaa54d979a1edeaab215d5a372fea2a1:
    ["Payment failures", "2026-10-14T01:55:00+05:30", "2026-10-14T02:16:00+05:30"],
  "0f6ad80c682e587fbecab70a329c8886f70153964c3d702391f3510d295f63fa":
    ["Healthy traffic", "2026-10-14T04:58:00+05:30", "2026-10-14T05:06:00+05:30"],
  "50368120a3c2045cd00dcd5fe8fb2e683f1f619dd8aa1cf838f9deaf13c039a8":
    ["Slow checkout", "2026-10-14T19:58:00+05:30", "2026-10-14T20:06:00+05:30"],
};
function runTitle(mode: string, id: string) {
  return (mode === "replay" ? octoberReplay[id]?.[0] : undefined) || "Snapshot " + id.slice(0, 8);
}
type RunCase = { item: ProactiveCase; reason: ReuseReason };
type Run = { id: string; cases: RunCase[]; windows: DetectorWindow[] };
function groupRuns(data: Inbox): Run[] {
  const groups = new Map<string, Run>();
  function group(id: string) {
    if (!groups.has(id)) groups.set(id, { id, cases: [], windows: [] });
    return groups.get(id)!;
  }
  for (const row of data.windows) group(row.dataset_id).windows.push(row);
  for (const item of data.cases) {
    group(item.dataset_id).cases.push({ item, reason: "new_case" });
    for (const observation of item.reuse?.observations || []) {
      if (observation.dataset_id !== item.dataset_id && observation.reason !== "new_case") {
        group(observation.dataset_id).cases.push({ item, reason: observation.reason });
      }
    }
  }
  return [...groups.values()].sort((a, b) =>
    Date.parse(b.windows[0]?.end || b.cases[0]?.item.start) -
    Date.parse(a.windows[0]?.end || a.cases[0]?.item.start));
}
const logDate = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone: "Asia/Kolkata" });
const logClock = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone: "Asia/Kolkata" });
function interval(start?: string, end?: string) {
  if (!start || !end) return "Window bounds unavailable";
  const a = new Date(start), b = new Date(end);
  const startDate = logDate.format(a), endDate = logDate.format(b);
  return startDate + " · " + logClock.format(a) + "–" +
    (startDate === endDate ? "" : endDate + " · ") + logClock.format(b) + " IST";
}
function CaseLink({ item, reason }: RunCase) {
  return <a className="caseRow" href={casePath("runs", item.id)}>
    <span className="caseIcon"><Icon name={reason === "new_case" ? "wave" : "history"} /></span>
    <span className="caseDescription"><strong>{item.summary}</strong><small>{reuseLabels[reason]} · {item.service} · <Stamp value={item.start} /></small></span>
    <span className="proStatus">{label(statusOf(item))}</span><Icon name="right" />
  </a>;
}
function RunHistory({ data }: { data: Inbox }) {
  const [expanded, setExpanded] = useState("");
  const runs = groupRuns(data);
  return <>
    <p className="pro-muted proIntro">{plural(runs.length, "ingestion run")}{data.mode === "replay" && " · replay"} · Log times in IST</p>
    <div className="caseList">
      {!runs.length && <p className="pro-empty">No ingestion runs are available.</p>}
      {runs.map(run => {
        const example = data.mode === "replay" ? octoberReplay[run.id] : undefined;
        const title = runTitle(data.mode, run.id);
        const start = example?.[1] || run.windows[run.windows.length - 1]?.start;
        const end = example?.[2] || run.windows[0]?.end;
        const services = new Set(run.windows.map(w => w.service));
        const opened = run.cases.filter(row => row.reason === "new_case");
        const reused = run.cases.length - opened.length;
        const complete = data.cases.length < 100;
        const quiet = run.windows.length > 0 && run.windows.every(w => w.rule === "clear");
        const ingested = opened[0]?.item.ingested_at;
        const open = expanded === run.id;
        return <div className="proRun" key={run.id}>
          <button type="button" className="caseRow proRunButton" aria-expanded={open}
            aria-controls={"run-" + run.id} onClick={() => setExpanded(open ? "" : run.id)}>
            <span className="caseIcon"><Icon name="clock" /></span>
            <span className="caseDescription"><strong>{interval(start, end)}</strong><small>{title}{services.size ? " · " + plural(services.size, "service") : ""}</small></span>
            <span className="proStatus">{!complete && "Listed: "}{opened.length} new · {reused} reused</span><Icon name={open ? "down" : "right"} />
          </button>
          {open && <div id={"run-" + run.id} className="proRunBody">
            {run.cases.length ? run.cases.map(row => <CaseLink key={row.item.id} {...row} />)
              : <p className="pro-empty"><strong>{quiet && complete ? "No investigation opened." : "No linked investigation in the returned cases."}</strong>
              {run.windows.length > 0 && run.windows.every(w => w.rule === "clear" && w.shadow.verdict === "normal") &&
                " All " + run.windows.length + " service windows had a clear rule verdict and a normal shadow score."}</p>}
            <dl className="eventMeta proRunMeta"><dt>Snapshot</dt><dd><code>{run.id}</code></dd>
              <dt>{example ? "Log coverage" : "Detector windows"}</dt><dd>{interval(start, end)}</dd>
              <dt>Ingested</dt><dd>{ingested ? <Stamp value={ingested} /> : "Time unavailable in this view"}</dd>
            </dl>
          </div>}
        </div>;
      })}
    </div>

  </>;
}

function useHistories(ids: string[], revision: number) {
  const key = [...new Set(ids)].sort().join(",");
  const [state, setState] = useState<{ key: string; data: Record<string, Turn[]>; errors: string[] }>();
  useEffect(() => {
    const controller = new AbortController();
    const run = async () => {
      const keys = key ? key.split(",") : [];
      const data: Record<string, Turn[]> = {}, errors: string[] = [];
      // Limit concurrent reads while keeping failures local to their investigation.
      for (let index = 0; index < keys.length && !controller.signal.aborted; index += 4) {
        await Promise.all(keys.slice(index, index + 4).map(async id => {
          try {
            const res = await api<{ items: Turn[] }>("investigations/" + encodeURIComponent(id) + "/turns", { signal: controller.signal });
            data[id] = res.items;
          } catch (e) {
            errors.push(errorMessage(e));
          }
        }));
      }
      if (!controller.signal.aborted) setState({ key, data, errors });
    };
    void run();
    return () => controller.abort();
  }, [key, revision]);
  return state?.key === key ? state : undefined;
}
function Citation({ id, turn, investigation, index }: { id: string; turn: string; investigation: string; index: number }) {
  const [open, setOpen] = useState(false);
  const [source, setSource] = useState<Evidence>(), [error, setError] = useState("");
  useEffect(() => {
    if (!open || source) return;
    const controller = new AbortController();
    const path = "investigations/" + encodeURIComponent(investigation) + "/evidence/" + encodeURIComponent(id) +
      "?turn_id=" + encodeURIComponent(turn);
    type Original = Evidence & { source_ref?: { object_key?: string; line_number?: number }; original_timestamp?: string };
    setError("");
    api<{ investigation_id: string; item: Original }>(path, { signal: controller.signal }).then(result => {
      const e = result.item;
      if (result.investigation_id !== investigation || e.event_id !== id) throw new Error("Source identity mismatch.");
      if (!controller.signal.aborted) setSource({ ...e, timestamp: e.original_timestamp || e.timestamp,
        object_key: e.source_ref?.object_key, line: e.source_ref?.line_number });
    }).catch(e => { if (!controller.signal.aborted) setError(errorMessage(e)); });
    return () => controller.abort();
  }, [open, source, investigation, turn, id]);
  return <details className="sourceEvent" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>Source {index + 1}{source ? " · " + source.service : ""}</summary>
    {error ? <p className="proNotice" role="alert">{error}</p> : source ?
      <><strong>{source.message}</strong><dl className="eventMeta">
        <dt>Service</dt><dd>{source.service}</dd><dt>Event time</dt><dd><Stamp value={source.timestamp} /></dd>
        <dt>Source event</dt><dd><code>{id}</code></dd>
        {source.trace_id && <><dt>Request trace</dt><dd><code>{source.trace_id}</code></dd></>}
        {source.object_key && <><dt>Source object</dt><dd><code>{source.object_key}{source.line != null && " · line " + source.line}</code></dd></>}
      </dl></> : <p className="pro-muted" role="status">Loading source…</p>}
  </details>;
}
function GraphLink({ item, tab, turn, report, children }: { item: ProactiveCase; tab: ProactiveTab; turn?: Turn; report?: boolean; children: ReactNode }) {
  const href = graphPath(item, tab, turn, report);
  return href ? <a className="caseOpen" href={href}>{children}<Icon name="right" /></a> :
    <p className="pro-muted">Investigation link pending.</p>;
}
function InvestigationReuse({ item }: { item: ProactiveCase }) {
  const reuse = item.reuse;
  if (!reuse) return null;
  const repeats = reuse.observations.filter(row => row.reason !== "new_case");
  return <section className="proDetailBlock">
    <h2><Icon name="history" />Investigation reuse</h2>
    <p>{reuse.reused_snapshot_count ? (
      plural(reuse.reused_snapshot_count, "later snapshot") + " linked to this case. The investigation uses its original evidence snapshot."
    ) : "No later snapshot has been recorded against this case."}</p>
    <details className="caseTiming">
      <summary>Snapshot history</summary>
      <dl className="eventMeta">
        <dt>Original evidence snapshot</dt><dd><code>{item.dataset_id}</code></dd>
        {repeats.map(row => <div className="metaPair" key={row.dataset_id}>
          <dt>{reuseLabels[row.reason]}</dt><dd><code>{row.dataset_id}</code></dd>
        </div>)}
      </dl>
    </details>
  </section>;
}
function CaseDetail({ item, tab, turns }: { item: ProactiveCase; tab: ProactiveTab; turns?: Turn[] }) {
  const original = turns?.[0], current = turns?.[turns.length - 1];
  const runbook = current?.snapshot.remediation;
  const status = statusOf(item);
  const times = [
    ["Observed", item.start], ["Ingested", item.ingested_at], ["Dataset ready", item.ready_at],
    ["Queued", item.queued_at], ["Investigation linked", item.dispatched_at],
    ["First finding", item.first_finding_at], ["Human decision", item.review_at],
  ];
  return <section className="caseDetail" aria-label="Case detail">
    <a className="proBack" href={casePath(tab)}><Icon name="back" />{tabTitles[tab]}</a>
    <div className="proTitle"><div><div className="caseFamily">{label(item.family)}</div><h1>{item.summary}</h1></div>
      <span className="proStatus">{label(status)}</span></div>
    <p className="pro-muted">{(item.services || [item.service]).join(" · ")} · <Stamp value={item.start} /></p>
    <section className="proDetailBlock"><h2><Icon name="crosshair" />Why this opened</h2><Events title="Trigger evidence" events={item.evidence || []} /></section>
    <section className="proDetailBlock"><h2><Icon name="data" />What the logs show</h2>
      {original?.snapshot.hypotheses?.map((h, i) => <div className="caseEvents proFindings" key={i}>
        <p>{h.summary}</p>{item.investigation_id && h.supporting_event_ids.map((id, index) =>
          <Citation key={id} id={id} turn={original.turn_id} investigation={item.investigation_id!} index={index} />)}</div>)}
      {!original?.snapshot.hypotheses?.length && <p className="pro-muted">{turns ? "No finding has been recorded for the opening turn." : "Opening-turn findings are unavailable."}</p>}
      {!!item.recoveries?.length && <Events title="Recovery observations" events={item.recoveries} />}
    </section>
    <section className="proDetailBlock"><h2><Icon name="verified" />Review and sign-off</h2>
      <p>{reviewTitles[status] || label(status)}{runbook?.id && " · " + runbook.id}{runbook?.title && " · " + runbook.title}</p>
      {current?.snapshot.review?.decision && <p className="pro-muted">Remediation decision · {label(current.snapshot.review.decision)}</p>}
      <p className="pro-muted">Final report · {current?.snapshot.report_review?.decision ? label(current.snapshot.report_review.decision) : current?.snapshot.report ? "Awaiting sign-off" : current ? "No report drafted" : "Report state unavailable"}</p>
      <div className="caseActions"><GraphLink item={item} tab={tab} turn={current}>Open investigation</GraphLink>
        {item.investigation_id && <code>{item.investigation_id}</code>}</div>
    </section>
    <InvestigationReuse item={item} />
    <details className="caseTiming"><summary>Case timing</summary><dl className="eventMeta">
      {times.map(([name, stamp]) => <div className="metaPair" key={name}><dt>{name}</dt><dd><Stamp value={stamp} /></dd></div>)}
    </dl></details>
  </section>;
}
function Review({ cases, histories }: { cases: ProactiveCase[]; histories?: Record<string, Turn[]> }) {
  const pending = cases.filter(c => Boolean(reviewTitles[statusOf(c)]));
  return <>
    <div className="proTitle"><h1>Review</h1><span className="count">{pending.length}</span></div>
    <p className="pro-muted proIntro">Investigations awaiting a decision</p>
    <div className="caseList">{!pending.length && <p className="pro-empty">No investigations are awaiting review.</p>}
      {pending.map(item => {
        const turns = item.investigation_id ? histories?.[item.investigation_id] : undefined;
        const current = turns?.[turns.length - 1];
        const runbook = statusOf(item) === "awaiting_remediation_review" ? current?.snapshot.remediation : undefined;
        const href = graphPath(item, "review", current);
        return <a className="caseRow" key={item.id} href={current && href ? href : casePath("review", item.id)}>
          <span className="caseIcon"><Icon name="file" /></span>
          <span className="caseDescription"><strong>{item.summary}</strong><small>
            {runbook ? runbook.id + " · " + runbook.title : item.service}</small></span>
          <span className="proStatus">{reviewTitles[statusOf(item)]}</span><Icon name="right" /></a>;
      })}
    </div>
  </>;
}
type ApprovedReport = { item: ProactiveCase; turn: Turn };
function approvedReports(cases: ProactiveCase[], histories?: Record<string, Turn[]>): ApprovedReport[] {
  return cases.flatMap(item =>
    (item.investigation_id ? histories?.[item.investigation_id] || [] : []).filter(turn =>
      turn.status === "completed" && turn.snapshot.report && turn.snapshot.answer_kind !== "context" &&
      ["approve", "edit_and_approve"].includes(turn.snapshot.report_review?.decision || "")
    ).map(turn => ({ item, turn })));
}
function Reports({ reports, ready, incomplete }: { reports: ApprovedReport[]; ready: boolean; incomplete: boolean }) {
  return <><div className="proTitle"><h1>Final reports</h1>{ready && !incomplete && <span className="count">{reports.length}</span>}</div>
    {!ready ? <p className="pro-muted" role="status">Reading report decisions…</p> :
      <div className="caseList">
        {reports.map(({ item, turn }) => <a key={item.id + turn.turn_id} className="caseRow" href={graphPath(item, "reports", turn, true) || casePath("reports", item.id)}>
          <span className="caseIcon"><Icon name="file" /></span><span className="caseDescription"><strong>{item.summary}</strong><small>{turn.question} · Turn {turn.sequence}</small></span>
          <span className="proStatus">Approved</span><Icon name="right" /></a>)}
        {!reports.length && <div className="pro-empty"><strong>{incomplete ? "Report history is incomplete." : "No approved reports yet."}</strong>
          <p>Reports appear here after final sign-off.</p><a className="proBack" href={casePath("review")}>Open review<Icon name="right" /></a></div>}
      </div>}
  </>;
}
function Chats({ cases }: { cases: ProactiveCase[] }) {
  const linked = cases.filter(item => item.investigation_id);
  return <section aria-label="Investigation chats">
    <div className="proTitle"><h1>Chats</h1><span className="count">{linked.length}</span></div>
    <div className="caseList">{linked.length ? linked.map(item =>
      <a className="caseRow" key={item.id} href={casePath("chats", item.id)}>
        <span className="caseIcon"><Icon name="message" /></span>
        <span className="caseDescription"><strong>{shortTitle(item)}</strong><small>{item.service} · <Stamp value={item.start} /></small></span>
        <span className="proStatus">{reviewTitles[statusOf(item)] || label(statusOf(item))}</span><Icon name="right" />
      </a>) : <p className="pro-empty">Investigation chats appear here when an ingestion opens a case.</p>}
    </div>
  </section>;
}
function ChatHistory({ item, turns, error }: { item: ProactiveCase; turns?: Turn[]; error?: string }) {
  const current = turns?.[turns.length - 1];
  const status = statusOf(item);
  return <section className="caseDetail" aria-label="Investigation conversation">
    <a className="proBack" href={casePath("chats")}><Icon name="back" />Chats</a>
    <div className="proTitle"><h1>{shortTitle(item)}</h1><span className="proStatus">{reviewTitles[status] || label(status)}</span></div>
    <p className="pro-muted">{item.service} · <Stamp value={item.start} /></p>
    <div className="caseActions proChatActions">
      {current && <GraphLink item={item} tab="chats" turn={current}>{reviewTitles[status] ? "Open pending review" : "Resume chat"}</GraphLink>}
      <a className="proBack" href={casePath("runs", item.id)}><Icon name="wave" />Incident details</a>
    </div>
    {!item.investigation_id ? <p className="pro-empty">This incident is waiting for an investigation.</p> :
      !turns ? <p className="pro-muted" role="status">{error ? "Conversation history unavailable." : "Loading conversation…"}</p> :
      !turns.length ? <p className="pro-empty">The investigation has no recorded turns yet.</p> :
      <ol className="proChatTurns" aria-label="Conversation turns">{turns.map(turn => {
        const state = turn.snapshot;
        const hypothesis = state.hypotheses?.[0];
        const report = state.report;
        const sources = [...new Set(report?.cited_event_ids || hypothesis?.supporting_event_ids || [])];
        return <li key={turn.turn_id} className="proChatTurn">
          <div className="proChatMeta"><strong>Turn {turn.sequence}</strong>
            {turn.created_at && <Stamp value={turn.created_at} />}
            <span className="proStatus">{reviewTitles[turn.status] || label(turn.status)}</span>
          </div>
          <h2>{turn.question}</h2>
          {report?.text ? <><h3>{state.answer_kind === "context" ? "Answer" : "Investigation report"}</h3><p className="proChatAnswer">{report.text}</p></> :
            hypothesis?.summary ? <><h3>Investigation finding</h3><p>{hypothesis.summary}</p></> : null}
          {sources.length > 0 && <details className="proChatSources"><summary>{plural(sources.length, "cited source")}</summary>
            {sources.map((id, index) => <Citation key={id} id={id} index={index} turn={turn.turn_id} investigation={item.investigation_id!} />)}
          </details>}
          <GraphLink item={item} tab="chats" turn={turn}>Open turn {turn.sequence}</GraphLink>
        </li>;
      })}</ol>}
  </section>;
}
type InboxProps = {
  caseId?: string;
  tab?: ProactiveTab;
  renderWorkspace: (navigation: ProactiveNavigation, content: ReactNode) => ReactNode;
};
export function ProactiveInbox({ caseId, tab = "runs", renderWorkspace }: InboxProps) {
  const [historyOpen, setHistoryOpen] = useState(false);
  const [compareOpen, setCompareOpen] = useState(false);
  const allWindows = tab === "runs" && !caseId && historyOpen;
  const [data, setData] = useState<Inbox & { allWindows: boolean }>(), [error, setError] = useState("");
  const [revision, refresh] = useState(0), [lastRead, setLastRead] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    let timer: number | undefined;
    async function load() {
      try {
        const signal = controller.signal;
        const next = await api<Inbox>(allWindows ? "proactive?limit=500" : "proactive?limit=1", { signal });
        const windows = [...next.windows];
        while (allWindows && next.available && windows.length < next.window_total) {
          const page = await api<Inbox>("proactive?limit=500&offset=" + windows.length, { signal });
          if (!page.windows.length) throw new Error("Window coverage changed. Refresh to read the latest runs.");
          windows.push(...page.windows);
        }
        if (!signal.aborted) {
          setData({ ...next, windows, allWindows }); setLastRead(n => n + 1); setError("");
        }
      } catch (e) {
        if (!controller.signal.aborted) {
          if (e instanceof HttpError && [401, 403].includes(e.status)) setData(undefined);
          setError(errorMessage(e));
        }
      }
      if (!controller.signal.aborted) timer = window.setTimeout(load, 60000);
    }
    void load();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [revision, allWindows]);
  const listed = data?.cases.find(item => item.id === caseId);
  const [archive, setArchive] = useState<{ key: string; item?: ProactiveCase; error?: string }>();
  useEffect(() => {
    if (!caseId || !data?.available || listed) return;
    const controller = new AbortController();
    api<Inbox>("proactive?case_id=" + encodeURIComponent(caseId), { signal: controller.signal }).then(result => {
      if (!controller.signal.aborted) setArchive({ key: caseId, item: result.cases.find(item => item.id === caseId) });
    }).catch(e => { if (!controller.signal.aborted) setArchive({ key: caseId, error: errorMessage(e) }); });
    return () => controller.abort();
  }, [caseId, data?.available, listed, revision]);
  const saved = caseId === archive?.key ? archive : undefined;
  const selected = listed || saved?.item;
  const cases = data?.available ? data.cases : [];
  const needHistory = caseId ? (selected ? [selected] : []) :
    tab === "reports" ? cases : tab === "review" ? cases.filter(item => reviewTitles[statusOf(item)]) : [];
  const histories = useHistories(needHistory.flatMap(item => item.investigation_id ? [item.investigation_id] : []), lastRead);
  const problem = error || saved?.error || histories?.errors[0];
  const reports = approvedReports(cases, histories?.data);
  const navigation: ProactiveNavigation = {
    ...caseNavigation(data),
    reports: tab === "reports" && !caseId && histories && !histories.errors.length ? reports.map(({item, turn}) => ({
      id: turn.turn_id, title: shortTitle(item) + " · " + turn.sequence, fullTitle: turn.question,
      href: graphPath(item, "reports", turn, true) || casePath("reports", item.id), status: "Approved",
    })) : undefined,
  };
  const content = <main className="proInbox" aria-label="Proactive Warroom"><div className="proContent proWorkspaceContent">
    {tab === "runs" && !caseId && <>
      <div className="proTitle"><h1>Incidents</h1></div>
      <DailyUploadHistory revision={lastRead} />
    </>}
    {problem && <div className="proNotice" role="alert">{problem} <button onClick={() => refresh(n => n + 1)}>Retry</button></div>}
    {!data && !error && <p className="pro-muted" role="status">Loading proactive observations…</p>}
    {data && !data.available && <p className="proNotice">Proactive observations are unavailable for this feed.</p>}
    {data?.available && (caseId ? selected ? tab === "chats" ?
      <ChatHistory key={selected.id} item={selected} turns={selected.investigation_id ? histories?.data[selected.investigation_id] : []} error={histories?.errors[0]} /> :
      <CaseDetail key={selected.id} item={selected} tab={tab} turns={selected.investigation_id ? histories?.data[selected.investigation_id] : []} /> :
      saved ? <p className="proNotice">This case is unavailable in this feed. <a href={casePath(tab)}>Return to {tabTitles[tab]}</a></p> :
        <p className="pro-muted" role="status">Opening case…</p> :
      tab === "runs" ? <>
        <ProactiveOverview revision={lastRead} titleFor={runTitle} formatInterval={interval} />
        <details className="caseTiming proDetector" open={historyOpen} onToggle={e => setHistoryOpen(e.currentTarget.open)}>
          <summary>{data.mode === "replay" ? "Replay detector history" : "Detector history"}</summary>{historyOpen && (data.allWindows ? <RunHistory data={data} /> :
            <p className="pro-muted" role="status">Reading detector history…</p>)}
        </details>
        <details className="caseTiming proDetector" open={compareOpen} onToggle={e => setCompareOpen(e.currentTarget.open)}>
          <summary>Detector comparison</summary>{compareOpen && <section className="comparison" aria-labelledby="proCompare">
            <div className="proTitle"><h2 id="proCompare">Detector comparison</h2></div>
            <figure className="proSvmDiagram">
              <img src="/payloom-svm.png" width="1680" height="1128"
                alt="Rules open or reuse investigations for service breaches. Oracle’s One-Class SVM independently compares event, request, warning and error counts in each two-minute service window with healthy traffic." />
              <figcaption>
                <span>Rules and SVM in the October 14 replay</span>
                <a href="/payloom-svm.png" target="_blank" rel="noopener noreferrer">Open full-size diagram</a>
              </figcaption>
            </figure>
            <DetectorWindows />
          </section>}
        </details>
      </> :
      tab === "chats" ? <Chats cases={cases} /> :
      tab === "review" ? <Review cases={cases} histories={histories?.data} /> :
        <Reports reports={reports} ready={!!histories} incomplete={!!histories?.errors.length || cases.length >= 100} />)}
  </div></main>;
  return <>{renderWorkspace(navigation, content)}</>;
}
