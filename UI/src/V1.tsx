import React, { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import "./style.css";

type Json = Record<string, any>;
async function api(path: string, init?: RequestInit): Promise<any> {
  const response = await fetch('/api/v1/' + path, init);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw Error(data.error?.message || 'Request failed');
  return data;
}
function App() {
  const [config, setConfig] = useState<Json>(), [items, setItems] = useState<Json[]>([]);
  const [id, setId] = useState(() => localStorage.getItem('payloom.v1.selected') || '');
  const [record, setRecord] = useState<Json>(), [turns, setTurns] = useState<Json[]>([]), [evidence, setEvidence] = useState<Json[]>([]);
  const [question, setQuestion] = useState(''), [service, setService] = useState(''), [time, setTime] = useState('');
  const [confirmation, setConfirmation] = useState('');
  const [source, setSource] = useState<Json>();
  const [response, setResponse] = useState(''), [error, setError] = useState(''), [busy, setBusy] = useState(false);
  const key = useRef<{signature: string; value: string}>();
  const refreshGeneration = useRef(0);
  const selectedId = useRef(id);
  selectedId.current = id;
  async function refresh(selected = id) {
    const generation = ++refreshGeneration.current;
    const list = await api('investigations'); setItems(list.items);
    if (!selected) return;
    const [detail, transcript, sources] = await Promise.all([api('investigations/' + selected), api('investigations/' + selected + '/turns'), api('investigations/' + selected + '/evidence')]);
    if (selectedId.current !== selected || generation !== refreshGeneration.current) return;
    setRecord(detail); setTurns(transcript.items); setEvidence(sources.items || []);
  }
  useEffect(() => { api('investigation-config').then(setConfig).catch(e => setError(e.message)); }, []);
  useEffect(() => {
    let alive = true;
    setRecord(undefined); setTurns([]); setEvidence([]); setSource(undefined);
    refresh(id).catch(e => { if (alive) setError(e.message); });
    if (!id) return () => { alive = false; };
    localStorage.setItem('payloom.v1.selected', id);
    const events = new EventSource('/api/v1/investigations/' + id + '/events');
    let refreshTimer: ReturnType<typeof setTimeout> | undefined;
    const update = () => { clearTimeout(refreshTimer); refreshTimer = setTimeout(() => { if (alive) refresh(id).catch(e => setError(e.message)); }, 300); };
    events.onopen = update; events.addEventListener('status', update); events.addEventListener('stage', update); events.addEventListener('error', update);
    return () => { alive = false; clearTimeout(refreshTimer); events.close(); };
  }, [id]);
  async function submit(path: string, body: Json, onSuccess: (result: Json) => void) {
    if (busy) return;
    const signature = path + JSON.stringify(body);
    if (key.current?.signature !== signature) key.current = { signature, value: crypto.randomUUID() };
    setBusy(true); setError('');
    try {
      const result = await api(path, {method:'POST', headers:{'Content-Type':'application/json','Idempotency-Key':key.current.value}, body:JSON.stringify(body)});
      key.current = undefined; onSuccess(result); await refresh(result.investigation_id || id);
    } catch (e) { setError((e as Error).message); await refresh().catch(() => {}); }
    finally { setBusy(false); }
  }
  function ask() {
    if (!question.trim()) return;
    if (!id) {
      const body: Json = {question, dataset_id:config?.dataset_id};
      if (service) body.service_hint = service;
      if (time) body.incident_time = new Date(time).toISOString();
      void submit('investigations', body, r => { setId(r.investigation_id); setQuestion(''); });
    } else void submit(`investigations/${id}/turns`, {question}, () => setQuestion(''));
  }
  const action = record?.current_action as Json | undefined;
  function review(decision: string) {
    if (!action || !record) return;
    const base = {expected_revision:record.revision}; let endpoint = ''; let body: Json = base;
    switch(action.type) {
      case 'clarification': endpoint='clarifications'; body={...base,response}; break;
      case 'remediation_review': endpoint='remediation-reviews'; body={...base,proposal_id:action.proposal_id,decision,comment:response || null,confirmation_runbook_id:confirmation || null}; break;
      case 'runbook_gap': endpoint='solutions'; body={...base,action:decision,text:response || null}; break;
      case 'runbook_publication': endpoint='runbook-publications'; body={...base,decision}; break;
      case 'report_review': endpoint='report-reviews'; body={...base,report_id:action.report_id,decision,...(decision === 'edit_and_approve' ? {edited_text:response} : {})}; break;
      case 'confirm_report_edit': endpoint='report-confirmations'; body={...base,report_id:action.report_id,decision}; break;
      default: return;
    }
    void submit(`investigations/${id}/${endpoint}`,body,() => setResponse(''));
  }
  const choices: Record<string,string[]> = {clarification:['submit'],remediation_review:['approved','rejected','changes_requested'],runbook_gap:['provide','skip'],runbook_publication:['approve','reject'],report_review:['approve','reject','edit_and_approve'],confirm_report_edit:['confirm','cancel']};
  return <div className="shell"><aside><header><b className="logo">P</b><strong>PayLoom</strong></header><button className="nav" onClick={() => {setId(''); localStorage.removeItem('payloom.v1.selected');}}>+ New investigation</button><div className="navLabel">SAVED INVESTIGATIONS</div>{items.map(item => <button className="nav" key={item.investigation_id} onClick={() => setId(item.investigation_id)}>{item.investigation_id.slice(0,8)} · {item.status}</button>)}</aside><main><div className="bar"><strong>Investigation workspace</strong></div>{error && <div role="alert">{error}</div>}<section className="landing"><h1>{id ? 'Investigation' : 'Start an investigation'}</h1>{record && <p role="status">{record.status}{record.progress_message && ` — ${record.progress_message}`}{record.error_code && ` — ${record.error_code}`}</p>}{record?.status === 'recovery_required' && <p>Recovery review is required before this investigation can continue.</p>}{record?.error_code === 'MODEL_INVALID_OUTPUT' && <p>OCI returned a response that could not be validated. Start a new investigation or ask an operator to check the model endpoint.</p>}{record?.error_code === 'MODEL_UNAVAILABLE' && <p>OCI is unavailable. Check the configured session and model endpoint, then try a new investigation.</p>}{turns.map(turn => <article className="room" key={turn.turn_id}><h3>{turn.question}</h3><p>{turn.status}</p>{turn.snapshot?.report?.text && <p>{turn.snapshot.report.text}</p>}{turn.snapshot?.aggregate && <details><summary>Count provenance</summary><pre>{JSON.stringify(turn.snapshot.aggregate,null,2)}</pre></details>}<pre>{JSON.stringify({findings:turn.snapshot?.hypotheses, coverage:turn.snapshot?.coverage},null,2)}</pre>{(turn.snapshot?.timeline_event_ids || []).map((eventId:string) => <button key={eventId} onClick={() => api(`investigations/${id}/evidence/${encodeURIComponent(eventId)}?turn_id=${encodeURIComponent(turn.turn_id)}`).then(data => setSource(data.item)).catch(e => setError(e.message))}>Inspect {eventId}</button>)}</article>)}{action && <article className="room"><h2>Engineer decision: {action.type}</h2><pre>{JSON.stringify(action,null,2)}</pre>{action.type === 'remediation_review' && action.runbook?.risk === 'high' && <label>Type runbook ID to approve <input aria-label="Runbook ID confirmation" value={confirmation} onChange={e => setConfirmation(e.target.value)} /></label>}<textarea aria-label="Decision text" value={response} onChange={e => setResponse(e.target.value)} />{(choices[action.type] || []).map(choice => <button key={choice} disabled={busy} onClick={() => review(choice)}>{choice.replace(/_/g,' ')}</button>)}</article>}{evidence.length > 0 && <details><summary>Original evidence ({evidence.length})</summary>{evidence.map(item => <button key={item.event_id} onClick={() => api(`investigations/${id}/evidence/${encodeURIComponent(item.event_id)}`).then(data => setSource(data.item)).catch(e => setError(e.message))}>{item.event_id} · {item.service}</button>)}</details>}{source && <article className="room"><h2>Original source: {source.event_id}</h2><button onClick={() => setSource(undefined)}>Close source</button><pre>{JSON.stringify(source,null,2)}</pre></article>}<div className="composer">{!id && config && <><label>Service <select value={service} onChange={e => setService(e.target.value)}><option value="">Choose automatically</option>{config.services.map((s:string) => <option key={s}>{s}</option>)}</select></label><label>Incident time <input type="datetime-local" value={time} onChange={e => setTime(e.target.value)} /></label><p>Dataset: {config.dataset_id}</p></>}<textarea aria-label="Incident question" value={question} onChange={e => setQuestion(e.target.value)} placeholder="Ask about the incident"/><button className="primary" onClick={ask} disabled={busy || !question.trim() || (!id && !config) || (!!id && record?.status !== 'completed')}>Send</button></div></section></main></div>;
}
createRoot(document.getElementById('root')!).render(<App/>);
