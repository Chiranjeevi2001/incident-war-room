import { useEffect, useRef, useState } from "react";
import { Icon } from "./Visuals";
import { api, errorMessage, investigationPath } from "./sessionNavigation";
import { istTimestamp as timestamp } from "./ingestionTime";
import "./proactiveOverview.css";

type Metric = "gateway_504_pct" | "payment_success_pct" | "p95_ms" | "worker_utilization";
type CaseLink = {
  case_id: string;
  investigation_id: string | null;
  reason: "new_case" | "same_signal" | "same_episode";
  family: string;
  summary: string;
};
type Reading = {
  dataset_id: string;
  event_id: string;
  service: string;
  timestamp: string;
  metric: Metric;
  values: Record<string, number>;
  threshold: number | null;
  object_key: string;
  line: number;
  links: CaseLink[];
};
type Run = {
  dataset_id: string;
  ready_at: string;
  coverage: { start: string; end: string }[] | null;
  window_start: string | null;
  window_end: string | null;
  event_count: number;
  window_count: number;
  flagged_windows: number;
  new_cases: number;
  reused_cases: number;
  trigger_count: number;
  triggers: Reading[];
};
type Overview = { available: boolean; mode: string; runs: Run[]; signals: Reading[] };
type Selection = { source: "job" | "chart"; key: string };
type OverviewProps = {
  revision: number;
  titleFor: (mode: string, id: string) => string;
  formatInterval: (start?: string, end?: string) => string;
};

const titles: Record<Metric, string> = {
  gateway_504_pct: "Gateway 504 rate",
  payment_success_pct: "Payment success",
  p95_ms: "Checkout p95",
  worker_utilization: "Busy payment workers",
};
const families: { title: string; icon: "wave" | "clock"; metrics: Metric[] }[] = [
  { title: "Availability", icon: "wave", metrics: ["gateway_504_pct", "payment_success_pct"] },
  { title: "Latency", icon: "clock", metrics: ["p95_ms", "worker_utilization"] },
];
const number = new Intl.NumberFormat("en-GB", { maximumFractionDigits: 2 });
const readingKey = (r: Reading) => [r.dataset_id, r.metric, r.event_id].join("/");

function measurement(r: Reading) {
  const v = r.values;
  if (r.metric === "p95_ms") {
    const observed = v.p95_ms / 1000;
    return { observed, max: Math.max(10, Math.ceil(observed)), value: number.format(observed) + " s",
      threshold: r.threshold === null ? null : r.threshold / 1000, unit: " s" };
  }
  if (r.metric === "worker_utilization") {
    return { observed: v.workers_busy, max: v.workers_max,
      value: number.format(v.workers_busy) + " / " + number.format(v.workers_max),
      threshold: r.threshold === null ? null : r.threshold * v.workers_max, unit: "" };
  }
  return { observed: v.observed_pct, max: 100, value: number.format(v.observed_pct) + "%",
    threshold: r.threshold, unit: "%" };
}

function MetricBar({ reading, metric, onInspect, selected }: {
  reading?: Reading; metric: Metric; onInspect: (r: Reading) => void; selected: boolean;
}) {
  if (!reading) return <div className="ovMissing"><span>{titles[metric]}</span><small>No eligible reading</small></div>;
  const { observed, max, value, threshold, unit } = measurement(reading);
  const onScale = (n: number) => Math.min(100, Math.max(0, n / max * 100)) + "%";
  const thresholdVisible = threshold !== null && threshold >= 0 && threshold <= max;
  const operator = metric === "payment_success_pct" ? "≤" : "≥";
  return <button className="ovMetric" aria-pressed={selected} onClick={() => onInspect(reading)} type="button">
    <span className="ovMetricTop"><span>{titles[metric]}</span><strong>{value}</strong></span>
    <span className="ovTrack" aria-hidden="true"><i style={{ width: onScale(observed) }} />
      {thresholdVisible && <b style={{ left: onScale(threshold) }} />}</span>
    <span className="ovAxis"><span>0{unit}</span><span>{threshold === null ? "Threshold unavailable" :
      "Trigger " + operator + " " + number.format(threshold) + unit}</span><span>{number.format(max)}{unit}</span></span>
    <span className="ovReadingTime"><time dateTime={reading.timestamp}>{timestamp(reading.timestamp)}</time>
      {reading.values.baseline_pct !== undefined && <> · Baseline {number.format(reading.values.baseline_pct)}%</>}</span>
  </button>;
}

function TriggerDetails({ reading, title }: { reading: Reading; title: string }) {
  const panel = useRef<HTMLElement>(null);
  useEffect(() => {
    panel.current?.focus({ preventScroll: true });
    panel.current?.scrollIntoView({ block: "nearest" });
  }, [reading.dataset_id, reading.event_id, reading.metric]);
  return <section ref={panel} tabIndex={-1} className="ovEvidence" aria-label="Trigger details" aria-live="polite">
    <h3>{titles[reading.metric]} · {measurement(reading).value}</h3>
    <p>{title} · <time dateTime={reading.timestamp}>{timestamp(reading.timestamp)}</time></p>
    <p>{reading.service} · <code>{reading.object_key}#L{reading.line}</code></p>
    {reading.links.length === 0 && <p>No investigation linked to this reading.</p>}
    {reading.links.map(link => <div className="ovCase" key={link.case_id}>
      <span className="ovDisposition"><Icon name={link.reason === "new_case" ? "branch" : "history"} />
        {link.reason === "new_case" ? "New investigation" : "Reused investigation"}</span>
      <strong>{link.summary}</strong>
      {link.reason !== "new_case" && <p>{link.reason === "same_signal" ?
        "This source event was already linked to the investigation." : "This signal belongs to the same ongoing incident."}</p>}
      <p>Case <code>{link.case_id}</code></p>
      {link.investigation_id ? <>
        <p>Investigation <code>{link.investigation_id}</code></p>
        <a className="caseOpen" href={investigationPath(link.investigation_id, link.case_id, "runs")}>
          Open investigation <Icon name="arrow" /></a>
      </> : <p>Awaiting an investigation link.</p>}
    </div>)}
  </section>;
}

export function ProactiveOverview({ revision, titleFor, formatInterval }: OverviewProps) {
  const [data, setData] = useState<Overview>();
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const [runId, setRunId] = useState("");
  const [selection, setSelection] = useState<Selection>();
  useEffect(() => {
    const controller = new AbortController();
    api<Overview>("proactive/overview", { signal: controller.signal }).then(result => {
      if (!controller.signal.aborted) { setData(result); setError(""); }
    }).catch(e => {
      if (!controller.signal.aborted) { setData(undefined); setError(errorMessage(e)); }
    });
    return () => controller.abort();
  }, [revision, retry]);
  if (error) return <p className="proNotice" role="alert">{error} <button onClick={() => setRetry(n => n + 1)}>Retry overview</button></p>;
  if (!data) return <p className="pro-muted" role="status">Loading ingestion overview…</p>;
  if (!data.available) return <p className="proNotice">The ingestion overview is unavailable for this feed.</p>;
  const replay = data.mode === "replay";
  const latest = data.runs[0];
  if (!latest) return <p className="pro-empty">{replay ? "No replay batches yet." : "No READY ingestions yet."}</p>;
  const run = data.runs.find(r => r.dataset_id === runId) || latest;
  const byMetric = new Map(data.signals.map(r => [r.metric, r]));
  const detail = selection && (selection.source === "job" ? run.triggers : data.signals).find(r => readingKey(r) === selection.key);
  const inspect = (source: Selection["source"], r: Reading) => {
    const key = readingKey(r);
    setSelection(prev => prev?.source === source && prev.key === key ? undefined : { source, key });
  };
  return <div className="proOverview">
    <section className="ovJob" aria-label={replay ? "Replay batch" : "Ingestion job"}>
      <div className="ovJobHead"><div>
        <p className="ovKicker">{replay ? "Demo replay" : "Ingestion job"}</p>
        <h2>{replay ? (run === latest ? "Last replay batch" : "Earlier replay batch") :
          (run === latest ? "Last ingestion job" : "Earlier ingestion job")}</h2>
      </div><label className="ovPicker">{replay ? "Inspect a replay batch" : "Inspect an ingestion"}
        <select value={run.dataset_id} onChange={e => {
          setRunId(e.target.value === latest.dataset_id ? "" : e.target.value); setSelection(undefined);
        }}>{data.runs.map(r => <option key={r.dataset_id} value={r.dataset_id}>
          {timestamp(r.ready_at)} · {titleFor(data.mode, r.dataset_id)}</option>)}</select>
      </label></div>
      <p className="ovMeta"><b>READY</b> · <time dateTime={run.ready_at}>{timestamp(run.ready_at)}</time> · {titleFor(data.mode, run.dataset_id)}</p>
      {run.coverage?.length ? run.coverage.map(c => <p key={c.start + c.end} className="ovMeta">
        Log coverage · {formatInterval(c.start, c.end)}</p>) :
        <p className="ovMeta">Detector windows · {formatInterval(run.window_start || undefined, run.window_end || undefined)}</p>}
      <dl className="overviewCounts">{[
        ["Events ingested", run.event_count], ["Flagged windows", run.flagged_windows],
        ["New cases", run.new_cases], ["Reused cases", run.reused_cases],
      ].map(([caption, value]) => <div key={caption}><dt>{caption}</dt><dd>{number.format(Number(value))}</dd></div>)}</dl>
      {run.trigger_count ? <div className="ovTriggers"><h3>{replay ? "Replay triggers" : "Ingestion triggers"}</h3>
        {run.triggers.map(r => <button type="button" key={readingKey(r)} onClick={() => inspect("job", r)}
          aria-pressed={selection?.source === "job" && selection.key === readingKey(r)}>
          {titles[r.metric]} <strong>{measurement(r).value}</strong><Icon name="right" /></button>)}
        {run.trigger_count > run.triggers.length && <p className="ovMeta">Showing {run.triggers.length} of {run.trigger_count} triggers.</p>}
      </div> : <p className="ovMeta">No rule triggers in this {replay ? "replay batch" : "ingestion"}.</p>}
      {selection?.source === "job" && detail && <TriggerDetails reading={detail} title={titleFor(data.mode, detail.dataset_id)} />}
    </section>
    <div className="ovChartHead"><h2>{replay ? "Replay checkout signals" : "Recorded checkout signals"}</h2>
      <p className="ovMeta">Latest reading per metric across {data.runs.length === 1 ? (replay ? "this replay batch" : "this ingestion") :
        "the " + data.runs.length + (replay ? " most recent replay batches" : " most recent ingestions")} · log times in IST</p></div>
    <div className="ovCharts">{families.map(f => <section className="ovChart" key={f.title} aria-label={f.title}>
      <h3><Icon name={f.icon} />{f.title}</h3>
      {f.metrics.map(m => {
        const r = byMetric.get(m);
        return <MetricBar key={m} reading={r} metric={m} onInspect={item => inspect("chart",item)}
          selected={!!r && selection?.source === "chart" && selection.key === readingKey(r)} />;
      })}
    </section>)}</div>
    {selection?.source === "chart" && detail && <TriggerDetails reading={detail} title={titleFor(data.mode, detail.dataset_id)} />}
  </div>;
}
