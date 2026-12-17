import {useEffect, useState} from 'react';
import './monitoring.css';

type RunStatus = 'completed' | 'failed' | 'paused' | 'recovery_required';
type Run = {
  id: string;
  started_at: string;
  kind: 'investigation' | 'followup' | 'resume' | 'source';
  status: RunStatus;
  duration_ms: number;
  stages: {name: string; label: string; duration_ms: number; status: RunStatus}[];
};
type RunFeed = {configured: boolean; runs: Run[]};

const statusLabel: Record<RunStatus, string> = {
  completed: 'Completed', failed: 'Failed', paused: 'Paused', recovery_required: 'Recovery required',
};
const kindLabel: Record<Run['kind'], string> = {
  investigation: 'Investigation', followup: 'Follow-up', resume: 'Resumed investigation', source: 'Source lookup',
};
const dateFormat = new Intl.DateTimeFormat(undefined, {
  month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit',
});

function duration(ms: number) {
  if (ms < 1000) return `${ms} ms`;
  if (ms < 60000) return `${(ms / 1000).toFixed(1)} s`;
  const seconds = Math.round(ms / 1000);
  return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
}

function Status({value}: {value: RunStatus}) {
  return <span className={`monitor-status ${value}`}>{statusLabel[value]}</span>;
}

export default function Monitoring() {
  const [hours, setHours] = useState('24');
  const [refresh, setRefresh] = useState(0);
  const [feed, setFeed] = useState<RunFeed>();
  const [pending, setPending] = useState(true);
  const [error, setError] = useState(false);
  const [failuresOnly, setFailuresOnly] = useState(false);
  const [selectedId, setSelectedId] = useState<string>();

  useEffect(() => {
    const controller = new AbortController();
    setPending(true);
    setError(false);
    (async () => {
      try {
        const response = await fetch(`/api/v1/monitoring/recent?hours=${hours}`, {signal: controller.signal});
        if (!response.ok) throw new Error('Monitoring query failed');
        const result: RunFeed = await response.json();
        if (!controller.signal.aborted) setFeed(result);
      } catch {
        if (!controller.signal.aborted) setError(true);
      } finally {
        if (!controller.signal.aborted) setPending(false);
      }
    })();
    return () => controller.abort();
  }, [hours, refresh]);

  const runs = feed?.runs || [];
  const failures = runs.filter(run => run.status === 'failed');
  const visibleRuns = failuresOnly ? failures : runs;
  const selected = visibleRuns.find(run => run.id === selectedId) || visibleRuns[0];
  const timingScale = Math.max(1, selected?.duration_ms || 0, ...(selected?.stages.map(stage => stage.duration_ms) || []));

  return <div className="monitoring">
    <div className="monitor-toolbar">
      <span className="monitor-source">LangSmith <span aria-hidden="true">·</span> Metadata only</span>
      <div className="monitor-controls">
        <select value={hours} aria-label="Monitoring time range" onChange={event => {
          setFeed(undefined);
          setHours(event.target.value);
        }}>
          <option value="24">Last 24 hours</option>
          <option value="168">Last 7 days</option>
        </select>
        <button className="monitor-refresh" onClick={() => setRefresh(value => value + 1)} disabled={pending}>
          {pending ? 'Loading…' : 'Refresh'}
        </button>
      </div>
    </div>
    {error && <p className="monitor-notice" role="alert">LangSmith runs could not be loaded. <span>{feed ? 'Showing the last loaded results.' : 'Use Refresh to try again.'}</span></p>}
    {!feed && pending && <p className="monitor-empty" role="status">Loading recent runs…</p>}
    {feed && !feed.configured && <p className="monitor-empty">LangSmith monitoring is disabled. Configure the local backend to collect run metrics.</p>}
    {feed?.configured && <>
      <dl className="monitor-summary" aria-label="Summary of listed runs">
        <div><dt>Recent runs</dt><dd>{runs.length}</dd></div>
        <div><dt>Failures</dt><dd className={failures.length ? 'monitor-failure-count' : undefined}>{failures.length}</dd></div>
        <div><dt>Waiting for input</dt><dd>{runs.filter(run => run.status === 'paused').length}</dd></div>
      </dl>
      <div className="monitor-grid">
        <section className="monitor-runs" aria-labelledby="monitor-runs-title">
          <div className="monitor-section-head">
            <h3 id="monitor-runs-title">Runs</h3>
            <button className="monitor-filter" aria-pressed={failuresOnly} onClick={() => setFailuresOnly(value => !value)}>Failures only</button>
          </div>
          {visibleRuns.length ? <ul className="monitor-run-list">{visibleRuns.map(run => <li key={run.id}>
            <button className="monitor-run" aria-pressed={selected?.id === run.id} onClick={() => setSelectedId(run.id)}>
              <span><b>{kindLabel[run.kind]}</b><time dateTime={run.started_at}>{dateFormat.format(new Date(run.started_at))}</time></span>
              <span><Status value={run.status}/><small>{duration(run.duration_ms)}</small></span>
            </button>
          </li>)}</ul> : <p className="monitor-empty">{failuresOnly ? 'No failures in the listed runs.' : 'No runs in this time range. Run an investigation, then refresh.'}</p>}
        </section>
        <section className="monitor-stages" aria-labelledby="monitor-stages-title">
          <div className="monitor-section-head">
            <h3 id="monitor-stages-title">Stage timings</h3>{selected && <span className="monitor-total">{duration(selected.duration_ms)} total</span>}
          </div>
          {selected?.stages.length ? <ol className="monitor-stage-list">{selected.stages.map((stage, index) => <li key={`${stage.name}-${index}`}>
            <div className="monitor-stage-label"><b>{stage.label}</b><span>{stage.status !== 'completed' && <Status value={stage.status}/>}<small>{duration(stage.duration_ms)}</small></span></div>
            <div className="monitor-stage-track" aria-hidden="true"><span className={stage.status} style={{width: `${stage.duration_ms / timingScale * 100}%`}}/></div>
          </li>)}</ol> : <p className="monitor-empty">{selected ? 'This run has no timed stages.' : 'Select a run to see its stages.'}</p>}
        </section>
      </div>
    </>}
  </div>;
}
