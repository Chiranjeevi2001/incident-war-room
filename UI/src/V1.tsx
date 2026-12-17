import React, {useEffect, useRef, useState} from 'react';
import {createRoot} from 'react-dom/client';
import './prototype.css';
import './prototype-live.css';
import './workspaceNavigation.css';
import { ProactiveSidebar } from './ProactiveSidebar';
import { ProactiveGraphEntry, type GraphWorkspace } from './ProactiveGraphEntry';
import Monitoring from './Monitoring';

type Json = Record<string, any>;
async function api(path: string, init?: RequestInit): Promise<any> {
  const response = await fetch('/api/v1/' + path, init);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw Error(data.error?.message || data.detail?.message || 'Request failed. Please try again.');
  return data;
}
const paths: Record<string,string> = {
  panel:'M4 4h16v16H4zM9 4v16', edit:'M14 5H6a3 3 0 00-3 3v10a3 3 0 003 3h10a3 3 0 003-3v-7M18 3a2 2 0 013 3l-9 9-4 1 1-4z',
  search:'M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0m-2 5 6 6', moon:'M20.8 14A9 9 0 0 1 10 3.2 9 9 0 1 0 20.8 14Z',
  sun:'M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5',
  send:'M12 20V4m-7 7 7-7 7 7', wave:'M2 12h4l3-8 5 16 3-8h5', file:'M5 3h9l5 5v13H5zM14 3v6h5M9 13h6M9 16h5',
  data:'M4 6c0-4 16-4 16 0s-16 4-16 0v12c0 4 16 4 16 0V6M4 12c0 4 16 4 16 0', close:'M6 6l12 12M18 6L6 18',
  right:'M9 6l6 6-6 6', info:'M12 11v5m0-9v.3M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0', bars:'M4 19V9m5 10V4m5 15v-6m5 6V7',
  branch:'M5 7v10m14-7v1a6 6 0 01-6 6H8M5 7a2 2 0 110-4 2 2 0 010 4Zm0 14a2 2 0 110-4 2 2 0 010 4Zm14-11a2 2 0 110-4 2 2 0 010 4Z',
  copy:'M9 8h11v13H9zM5 17H4V3h11v1', external:'M6 18 18 6M7 6h11v11'
};
function Icon({name}:{name:string}) {return <svg className="ico" data-glyph={name} viewBox="0 0 24 24" aria-hidden="true"><path d={paths[name] || paths.info}/></svg>}
function Mark(){return <svg className="emblem" viewBox="0 0 32 32" fill="none" aria-hidden="true"><g stroke="currentColor" strokeWidth="3.2" strokeLinecap="round"><path d="M2.5 18 10 7M5.8 24 18.3 5.5M13.8 26.5 26.3 8M22 25 29.5 14"/></g></svg>}
function Weave(){return <svg viewBox="0 0 176 82" fill="none" aria-hidden="true">{Array.from({length:19},(_,i)=>{const t=i/18;return <path key={i} d={`M2 ${45-9*t} C 33 ${47+16*t} 42 ${-20+58*t} 69 ${28+31*t} S 102 ${73-47*t} 119 ${37-13*t} S 145 ${39+29*t} 174 ${41-4*t}`} stroke={i<6?'#b28769':i<11?'#779693':'#45786b'} strokeWidth="1.1" opacity=".83"/>})}</svg>}
function AnswerText({text}:{text:string}){const split=text.match(/^(.+?[.!?])(?:\s+|$)([\s\S]*)$/);return <p className="answer-text"><strong className="answer-lead">{split?split[1]:text}</strong>{split?.[2]&&<> {split[2]}</>}</p>}
const nice=(s:string)=>s?.replace(/_/g,' ') || '';
const clock=(value:string)=>{const date=new Date(value);return Number.isNaN(date.getTime())?'—':date.toLocaleTimeString('en-GB', {hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false})};
const labels:Record<string,string>={followup_consent:'Investigate further?',clarification:'More detail needed',remediation_review:'Review suggested runbook',runbook_gap:'No matching runbook found',runbook_publication:'Publish proposed runbook?',report_review:'Review the report',confirm_report_edit:'Confirm report edit'};
const choices:Record<string,Array<[string,string]>>={followup_consent:[['yes','Yes'],['no','No']],clarification:[['submit','Submit']],remediation_review:[['approved','Approve'],['rejected','Reject'],['changes_requested','Request changes']],runbook_gap:[['provide','Submit solution'],['skip','Skip']],runbook_publication:[['approve','Approve'],['reject','Reject']],report_review:[['approve','Approve report'],['reject','Reject'],['edit_and_approve','Edit and approve']],confirm_report_edit:[['confirm','Confirm'],['cancel','Cancel']]};
const starters=[['Why did payments fail around 2 a.m.?','wave'],['Show the impact of the outage on customers.','bars'],['Trace a failed checkout across services.','branch']];
const investigationIdPattern = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

function EvidenceView({events, cited, open, hasMore, loadMore}:{events:Json[];cited:string[];open:(id:string)=>void;hasMore:boolean;loadMore:()=>void}){
  const [tab,setTab]=useState('timeline'),[expanded,setExpanded]=useState(false),[traceKey,setTraceKey]=useState('');
  const ordered=[...events].sort((a,b)=>Date.parse(a.timestamp)-Date.parse(b.timestamp));
  const traces=new Map<string,Json[]>();
  for(const e of ordered){if(e.trace_id){const key=JSON.stringify([e.dataset_id,e.trace_id]);traces.set(key,[...(traces.get(key)||[]),e])}}
  const traceOptions=Array.from(traces.entries()).filter(([,group])=>new Set(group.map(e=>e.service)).size>1)
    .sort((a,b)=>Number(b[1].some(e=>cited.includes(e.event_id)))-Number(a[1].some(e=>cited.includes(e.event_id))));
  const trace=traceOptions.find(([key])=>key===traceKey)?.[1]||traceOptions[0]?.[1];
  const chosen=tab==='trace'?(trace||[]):tab==='timeline'?ordered.filter(e=>cited.includes(e.event_id)):ordered;
  const shown=expanded?chosen:chosen.slice(0,6);
  const metric=ordered.flatMap(e=>Object.keys(e.fields||{}).filter(k=>k.startsWith('baseline_')).map(k=>{
    const baseline=e.fields[k],observed=e.fields['observed_'+k.slice(9)];
    return typeof baseline==='number'&&Number.isFinite(baseline)&&typeof observed==='number'&&Number.isFinite(observed)?{event:e,name:k.slice(9),baseline,observed}:null;
  }).filter(Boolean)).slice(0,2) as {event:Json;name:string;baseline:number;observed:number}[];
  return <div className="evidenceGrid"><div className="evidenceBody"><div className="tabRow">
    {[['timeline','Timeline'],['trace','Request trace'],['all','All logs']].map(([value,label])=><button className="evidenceTab" key={value} aria-pressed={tab===value} onClick={()=>{setTab(value);setExpanded(false)}}>{label}{value==='all'&&<small>{events.length}{hasMore?'+':''}</small>}</button>)}
    <span className="scopeAction">Selected records</span></div><div className="evidencePane">{tab==='trace'&&traceOptions.length>0&&<label className="trace-picker">Request trace <select aria-label="Request trace" value={traceOptions.some(([key])=>key===traceKey)?traceKey:traceOptions[0][0]} onChange={e=>{setTraceKey(e.target.value);setExpanded(false)}}>{traceOptions.map(([key,group])=><option key={key} value={key}>{group[0].trace_id} · {new Set(group.map(e=>e.service)).size} services</option>)}</select></label>}<div className="box">
      {shown.map(item=><button className="event" key={item.event_id} onClick={()=>open(item.event_id)}><time>{clock(item.original_timestamp||item.timestamp)}</time><span className="dot" style={{'--tone':item.level==='ERROR'?'#b86951':'#719386'} as React.CSSProperties}/><span><b>{item.message}</b><small>{item.service} · {item.level}</small></span><Icon name="external"/></button>)}
      {!chosen.length&&<p className="muted">{tab==='trace'?'No cross-service trace is available in the selected records.':tab==='timeline'?'No cited records are available in this selection.':'No records were selected.'}</p>}
    </div>{chosen.length>6&&<button className="tiny" onClick={()=>setExpanded(!expanded)}>{expanded?'Show fewer records':'Show more records'}</button>}{tab==='all'&&hasMore&&<button className="tiny" onClick={loadMore}>Load more source records</button>}</div></div>
    {metric.length>0&&<aside className="insights"><div className="impactPanel"><div className="boxHead"><b>Observed measurements</b></div>{metric.map((m,i)=>{
      const max=Math.max(Math.abs(m.baseline),Math.abs(m.observed),1),width=Math.min(100,Math.abs(m.observed)/max*100);
      return <button className="meter" key={m.event.event_id+':'+i} onClick={()=>open(m.event.event_id)}><span className="meterLabel">{nice(m.event.fields?.event||m.name)} <Icon name="external"/></span><span className="measure"><b>{m.observed}{m.name==='pct'?'%':''}</b><span>from {m.baseline}{m.name==='pct'?'%':''}</span></span><span className="stripes" style={{'--tone':'#719386','--value':width+'%'} as React.CSSProperties}><i/></span></button>
    })}</div><p className="uncertain"><Icon name="info"/>Measurements are source observations, not proof of causation.</p></aside>}
  </div>
}
const entry = new URLSearchParams(location.search);
const fromInbox = entry.get('from') === 'proactive';
const caseId = entry.get('case');
const sourceTab = entry.get('tab');
const tabSuffix = sourceTab === 'chats' || sourceTab === 'review' || sourceTab === 'reports' ? '?tab=' + sourceTab : '';
const inboxHome = './#/proactive';
const inboxHref = inboxHome + (caseId && /^[a-zA-Z0-9_-]+$/.test(caseId) ? '/' + caseId : '') + tabSuffix;
function initialInvestigationId() {
  const linkedId = entry.get('investigation');
  if (fromInbox) return linkedId && /^[a-zA-Z0-9_-]+$/.test(linkedId) ? linkedId : '';
  if (linkedId && investigationIdPattern.test(linkedId)) return linkedId.toLowerCase();
  const saved = localStorage.getItem('payloom.v1.selected');
  return saved && /^[a-zA-Z0-9_-]+$/.test(saved) ? saved : '';
}

function App({workspace}: {workspace?: GraphWorkspace}){
  const [config,setConfig]=useState<Json>(),[items,setItems]=useState<Json[]>([]);
  const [id,setId]=useState(initialInvestigationId);
  const [record,setRecord]=useState<Json>(),[turns,setTurns]=useState<Json[]>([]),[evidence,setEvidence]=useState<Json[]>([]),[evidenceNext,setEvidenceNext]=useState<string|null>(null);
  const [question,setQuestion]=useState(''),[time,setTime]=useState(''),[service,setService]=useState('');
  const [response,setResponse]=useState(''),[confirmation,setConfirmation]=useState(''),[source,setSource]=useState<Json>();
  const [dialog,setDialog]=useState(''),[search,setSearch]=useState(''),[error,setError]=useState(''),[busy,setBusy]=useState(false),[folded,setFolded]=useState(()=>{try{return fromInbox && sessionStorage.getItem('payloom.sidebar.folded')==='true'}catch{return false}}),[drawer,setDrawer]=useState(false);
  const [reportTurnId,setReportTurnId]=useState('');
  const openReportOnEntry = useRef(entry.get('view') === 'report' ? entry.get('turn_id') : null);

  const [pendingDecision,setPendingDecision]=useState(''), [sourcePending,setSourcePending]=useState(false), [sourceError,setSourceError]=useState('');
  const sourceRequest=useRef<AbortController>(), submitting=useRef(false);
  const [theme,setTheme]=useState(()=>localStorage.getItem('payloom.theme') || (matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light'));
  const key=useRef<{signature:string;value:string}>(), selectedId=useRef(id), generation=useRef(0), sheet=useRef<HTMLDialogElement>(null), scroll=useRef<HTMLDivElement>(null);
  const pages=useRef<{id:string;turn:string;items:Json[];next:string|null}>({id:'',turn:'',items:[],next:null}); selectedId.current=id;
  useEffect(()=>{document.documentElement.dataset.theme=theme; localStorage.setItem('payloom.theme',theme)},[theme]);
  useEffect(()=>{if(dialog && sheet.current && !sheet.current.open) sheet.current.showModal(); else if(!dialog && sheet.current?.open) sheet.current.close()},[dialog]);
  useEffect(()=>{const onKey=(e:KeyboardEvent)=>{if(!fromInbox && (e.metaKey||e.ctrlKey)&&e.key.toLowerCase()==='k'){e.preventDefault();setDialog('search')}};document.addEventListener('keydown',onKey);return()=>document.removeEventListener('keydown',onKey)},[]);
  const entryTurn = useRef(fromInbox && sourceTab === 'chats' ? entry.get('turn_id') : null);
  useEffect(() => {
    if (!id || !scroll.current || !turns.length) return;
    if (id === entry.get('investigation') && entryTurn.current) {
      const node = document.getElementById('turn-' + entryTurn.current);
      entryTurn.current = null;
      if (node) { node.scrollIntoView({block:'start'}); return; }
    }
    scroll.current.scrollTop = scroll.current.scrollHeight;
  }, [id, turns.length, record?.status]);
  async function refresh(selected=id, includeList=false){
    const seq=++generation.current;
    if(!selected){if(fromInbox)return;const list=await api('investigations');if(seq===generation.current)setItems(list.items||[]);return}
    const detailRequest=api('investigations/'+selected).then(detail=>{
      if(selectedId.current===selected&&seq===generation.current)
        setRecord(current=>(current?.revision??0)>detail.revision?current:detail);
      return detail;
    });
    const [detail,history,sources,list]=await Promise.all([detailRequest,api('investigations/'+selected+'/turns'),api('investigations/'+selected+'/evidence?limit=100'),includeList&&!fromInbox?api('investigations'):Promise.resolve(null)]);
    if(list && selectedId.current===selected)setItems(list.items||[]);
    if(selectedId.current!==selected || seq!==generation.current)return;
    if(!list)setItems(current=>current.map(item=>item.investigation_id===selected?{...item,...detail}:item));
    const historyItems=history.items||[], turn=historyItems[historyItems.length-1]?.turn_id||'', first=sources.items||[];
    const prior=pages.current, same=prior.id===selected&&prior.turn===turn&&prior.items.length>first.length&&first.every((e:Json,i:number)=>e.event_id===prior.items[i]?.event_id);
    pages.current=same?prior:{id:selected,turn,items:first,next:sources.next_cursor||null};
    setTurns(historyItems);setEvidence(pages.current.items);setEvidenceNext(pages.current.next);
    const requestedTurn = openReportOnEntry.current;
    if (requestedTurn && selected === entry.get('investigation')) {
      openReportOnEntry.current = null;
      const chosen = historyItems.find((turn:Json)=>turn.turn_id === requestedTurn &&
        turn.snapshot?.report && turn.snapshot?.answer_kind !== 'context');
      if (chosen) { setReportTurnId(requestedTurn); setDialog('report'); }
    }
  }
  useEffect(()=>{api('investigation-config').then(setConfig).catch(e=>setError(e.message))},[]);
  useEffect(()=>{
    const url = new URL(window.location.href);
    if ((fromInbox && id) || investigationIdPattern.test(id)) url.searchParams.set('investigation', id);
    else url.searchParams.delete('investigation');
    if (url.href !== window.location.href) history.replaceState(history.state, '', url);
    let alive=true;sourceRequest.current?.abort();setDialog('');setRecord(undefined);setTurns([]);setEvidence([]);setSource(undefined);setReportTurnId('');
    setResponse('');setConfirmation('');
    let draft = '';
    try { if (workspace && id) draft=sessionStorage.getItem('payloom.proactive.draft.'+id) || ''; } catch {}
    setQuestion(draft);setPendingDecision('');setError('');
    refresh(id,true).catch(e=>{if(alive)setError(e.message)});
    if (!fromInbox) {
      if (id) localStorage.setItem('payloom.v1.selected',id);
      else localStorage.removeItem('payloom.v1.selected');
    }
    if(!id)return()=>{alive=false};
    const events=new EventSource('/api/v1/investigations/'+id+'/events');let timer:ReturnType<typeof setTimeout>,running=false,pending=false;
    const update=()=>{clearTimeout(timer);timer=setTimeout(async()=>{
      if(!alive)return;if(running){pending=true;return}running=true;
      try{await refresh(id)}catch(e){if(alive)setError((e as Error).message)}
      finally{running=false;if(pending&&alive){pending=false;update()}}
    },300)};
    events.onopen=update;events.addEventListener('status',update);
    events.addEventListener('stage',(event:Event)=>{
      try{const stage=JSON.parse((event as MessageEvent).data);if(alive&&selectedId.current===id)setRecord(current=>current?.status==='investigating'&&(stage.revision==null||stage.revision===current.revision)?{...current,stage:stage.stage,progress_message:stage.message}:current)}catch{update()}
    });
    events.addEventListener('error',update);
    return()=>{alive=false;clearTimeout(timer);events.close()};
  },[id]);
  async function submit(path:string, body:Json, done:(r:Json)=>void){
    if(submitting.current)return;submitting.current=true;const signature=path+JSON.stringify(body);if(key.current?.signature!==signature)key.current={signature,value:crypto.randomUUID()};
    setBusy(true);setError('');
    let result:Json;
    try{
      result=await api(path,{method:'POST',headers:{'Content-Type':'application/json','Idempotency-Key':key.current.value},body:JSON.stringify(body)});
    }catch(e){
      setError((e as Error).message);submitting.current=false;setBusy(false);setPendingDecision('');void refresh().catch(()=>{});return;
    }
    key.current=undefined;
    if(result.investigation_id===selectedId.current){
      setRecord(current=>current?{...current,status:result.status||'queued',revision:result.revision??current.revision,progress_message:null,current_action:null}:current);
    }
    done(result);workspace?.reload();submitting.current=false;setBusy(false);setPendingDecision('');
    void refresh(result.investigation_id||id,true).catch(e=>setError((e as Error).message));
  }
  function editQuestion(value:string){
    setQuestion(value);
    if (!workspace || !id) return;
    try {
      const draftKey='payloom.proactive.draft.'+id;
      if(value) sessionStorage.setItem(draftKey,value); else sessionStorage.removeItem(draftKey);
    } catch {}
  }
  function ask(value=question){
    const q=value.trim();
    if(!q||submitting.current||(id?record?.status!=='completed':!config))return;
    if(!id){const body:Json={question:q,dataset_id:config?.dataset_id};if(service)body.service_hint=service;if(time)body.incident_time=new Date(time).toISOString();void submit('investigations',body,r=>{setId(r.investigation_id);setQuestion('')})}
    else void submit(`investigations/${id}/turns`,{question:q},()=>editQuestion(''));
  }
  const action=record?.current_action as Json|undefined;
  function decisionDisabled(value:string){
    if(busy)return true;
    if(action?.type==='remediation_review'&&value==='approved'&&String(action.runbook?.risk||'').toLowerCase()==='high')
      return confirmation.trim()!==action.runbook?.id;
    return ((action?.type==='clarification'&&value==='submit')
      ||(action?.type==='remediation_review'&&value==='changes_requested')
      ||(action?.type==='runbook_gap'&&value==='provide')
      ||(action?.type==='report_review'&&value==='edit_and_approve'))&&!response.trim();
  }
  function review(decision:string){
    if(!action||!record||submitting.current||decisionDisabled(decision))return;const base={expected_revision:record.revision};let endpoint='',body:Json=base;
    switch(action.type){case 'clarification':endpoint='clarifications';body={...base,response};break;
      case 'followup_consent':endpoint='followup-decisions';body={...base,decision};break;
      case 'remediation_review':endpoint='remediation-reviews';body={...base,proposal_id:action.proposal_id,decision,comment:response||null,confirmation_runbook_id:confirmation||null};break;
      case 'runbook_gap':endpoint='solutions';body={...base,action:decision,text:response||null};break;
      case 'runbook_publication':endpoint='runbook-publications';body={...base,decision};break;
      case 'report_review':endpoint='report-reviews';body={...base,report_id:action.report_id,decision,...(decision==='edit_and_approve'?{edited_text:response}:{})};break;
      case 'confirm_report_edit':endpoint='report-confirmations';body={...base,report_id:action.report_id,decision};break;default:return}
    setPendingDecision(decision);
    void submit(`investigations/${id}/${endpoint}`,body,()=>{setResponse('');setConfirmation('')});
  }
  async function openSource(eventId:string,turnId?:string){
    sourceRequest.current?.abort();
    const controller=new AbortController();
    sourceRequest.current=controller;
    const preview=pages.current.turn===turnId?pages.current.items.find(item=>item.event_id===eventId):undefined;
    setSource(preview);setSourcePending(true);setSourceError('');setDialog('source');
    const suffix=turnId?'?turn_id='+encodeURIComponent(turnId):'';
    try{
      const data=await api(`investigations/${id}/evidence/${encodeURIComponent(eventId)}${suffix}`,{signal:controller.signal});
      if(!controller.signal.aborted)setSource(data.item);
    }catch(e){
      if(!controller.signal.aborted)setSourceError((e as Error).message);
    }finally{
      if(!controller.signal.aborted)setSourcePending(false);
    }
  }
  async function loadMoreEvidence(){
    const prior=pages.current;if(!prior.next||prior.id!==id)return;
    try{const next=await api(`investigations/${id}/evidence?limit=100&cursor=${encodeURIComponent(prior.next)}`);
      if(pages.current!==prior||selectedId.current!==id)return;
      const seen=new Set(prior.items.map(e=>e.event_id));const items=[...prior.items,...(next.items||[]).filter((e:Json)=>!seen.has(e.event_id))];
      pages.current={...prior,items,next:next.next_cursor||null};setEvidence(items);setEvidenceNext(pages.current.next);
    }catch(e){setError((e as Error).message)}
  }
  const last=turns[turns.length - 1], active=!!id;
  const reportTurns=turns.filter(turn=>turn.snapshot?.report && turn.snapshot?.answer_kind!=='context');
  const reportTurn=reportTurns.find(turn=>turn.turn_id===reportTurnId)||reportTurns[reportTurns.length-1];
  const selectedReport=reportTurn?.snapshot?.report || (record?.report && !last?.snapshot?.answer_kind ? record.report : undefined);
  const displayStatus=record?.progress_message || (record?.status==='completed'?'Investigation complete':nice(record?.status));
  const toggle=()=>{
    if(matchMedia('(max-width:830px)').matches) setDrawer(!drawer);
    else {
      setFolded(!folded);
      if (workspace) { try { sessionStorage.setItem('payloom.sidebar.folded',String(!folded)); } catch {} }
    }
  };
  useEffect(() => {
    if (!workspace) return;
    const mq=matchMedia('(max-width:830px)');
    const sync=()=>{
      const room=document.getElementById('room'), rail=document.getElementById('rail');
      if(room) room.inert=mq.matches && drawer;
      if(rail) rail.inert=mq.matches && !drawer;
    };
    const escape=(e:KeyboardEvent)=>{if(drawer && e.key==='Escape')setDrawer(false)};
    sync(); mq.addEventListener('change',sync); document.addEventListener('keydown',escape);
    return ()=>{mq.removeEventListener('change',sync);document.removeEventListener('keydown',escape)};
  }, [drawer, !!workspace]);
  return <div className={fromInbox ? 'graphFromInbox' : undefined}>
    {fromInbox&&<nav className="graphReturn" aria-label="Proactive navigation"><a href={id === entry.get("investigation") ? inboxHref : inboxHome + tabSuffix}><Icon name="panel"/>Back to Proactive Warroom</a></nav>}
    <div id="layout" className={`${active?'wideAnswer':'landing'}${folded?' folded':''}${drawer?' drawer':''}`}>
    {workspace ? <ProactiveSidebar navigation={workspace.navigation} caseId={workspace.caseId}
      tab={sourceTab === 'chats' || sourceTab === 'review' || sourceTab === 'reports' ? sourceTab : 'runs'}
      hrefPrefix="./" close={toggle} onNavigate={()=>setDrawer(false)} /> : <aside id="rail" aria-label="Chat sidebar"><a className="skip-link" href="#question">Skip to question</a>
      <div className="brandRow"><div className="brand"><Mark/>PayLoom</div><button className="icon themeToggle" onClick={()=>setTheme(theme==='dark'?'light':'dark')} aria-label={theme==='dark'?'Switch to light mode':'Switch to dark mode'}><Icon name={theme==='dark'?'sun':'moon'}/></button><button className="icon" onClick={toggle} aria-label="Close sidebar"><Icon name="panel"/></button></div>
      <nav aria-label="Workspace"><button className="navAction new" onClick={()=>{setId('');setDrawer(false);setError('')}}><Icon name="edit"/>New chat</button><button className="navAction" onClick={()=>setDialog('search')}><Icon name="search"/>Search chats</button></nav>
      <div className="sectionLabel">Sessions</div><div id="threads" aria-label="Previous sessions">{items.length===0?<p className="muted rail-empty">Your chats will appear here.</p>:items.map(item=><div key={item.investigation_id} className={'thread'+(id===item.investigation_id?' active':'')}><button className="threadName" onClick={()=>{setId(item.investigation_id);setDrawer(false);setError('')}}><Icon name="wave"/><span>{item.question||'Investigation'}</span></button></div>)}</div>
      <button className="navAction saved" onClick={()=>setDialog('reports')}><Icon name="file"/>Incident reports</button><div className="railFoot"><span className="database"><Icon name="data"/></span><span><b>Payment logs</b><small>{config?.services?.length || 0} services · authorized dataset</small></span></div>
    </aside>}<button id="scrim" aria-label="Dismiss sidebar" onClick={()=>setDrawer(false)}/>
    <div id="room"><header className="topbar nav"><button id="toggle" className="icon" onClick={toggle} aria-label="Open sidebar"><Icon name="panel"/></button><span className="roomIcon"><Icon name="wave"/></span><span id="title">{active?(turns[0]?.question||record?.question||items.find(x=>x.investigation_id===id)?.question||'Investigation'):'New chat'}</span><div className="spacer"/><button className="plain monitor-trigger" onClick={()=>setDialog('monitoring')} aria-label="Monitoring" title="Monitoring"><Icon name="bars"/><span>Monitoring</span></button>{selectedReport&&<button className="plain" onClick={()=>setDialog('report')}><Icon name="file"/>Report</button>}<button className="icon themeToggle" onClick={()=>setTheme(theme==='dark'?'light':'dark')} aria-label={theme==='dark'?'Switch to light mode':'Switch to dark mode'}><Icon name={theme==='dark'?'sun':'moon'}/></button></header>
      <main><section className="hero chatScene" aria-label="Incident investigation"><div id="scroll" ref={scroll}><div id="feed" role="log" aria-label="Conversation" aria-live="polite">
        {turns.map((turn,index)=>{const snap=turn.snapshot||{}, report=snap.report, hypotheses=snap.hypotheses||[], ids=report?.cited_event_ids||hypotheses.flatMap((h:Json)=>h.supporting_event_ids||[]), isLast=index===turns.length-1;
          return <article className="turn incidentTurn" id={"turn-" + turn.turn_id} key={turn.turn_id}><h3 className="user">{turn.question}</h3><div className="reply"><div className="lineTop"><Mark/><b>PayLoom</b><small>{nice(turn.status)}</small>{report?.text&&<button className="tiny copy-answer" onClick={()=>navigator.clipboard.writeText(report.text)}><Icon name="copy"/>Copy answer</button>}</div>
            {(report?.text || hypotheses.length>0)&&<div className="finding"><div className="subhead"><Icon name="info"/>{report?.text?'Investigation findings':'Working hypothesis'}</div><AnswerText text={report?.text || hypotheses.map((h:Json)=>h.summary).join(' ')}/>{!report?.text&&hypotheses.flatMap((h:Json)=>h.unknowns||[]).map((u:string,i:number)=><p className="muted" key={i}>Unknown: {u}</p>)}</div>}
            {ids.length>0&&<div className="refs" aria-label="Citations">{Array.from(new Set<string>(ids)).slice(0,8).map((eventId,i)=><button className="cite" key={eventId} onClick={()=>openSource(eventId,turn.turn_id)}>Source {i+1}<Icon name="external"/></button>)}</div>}
            {isLast&&evidence.length>0&&<EvidenceView events={evidence} cited={ids} open={eventId=>openSource(eventId,turn.turn_id)} hasMore={!!evidenceNext} loadMore={()=>void loadMoreEvidence()}/>}
            {snap.aggregate&&<p className="uncertain"><Icon name="info"/>Count covers {snap.aggregate.matched_records} matching records in the authorized window. Sources shown are examples.</p>}
            {(snap.coverage?.warnings||[]).length>0&&<details className="limits"><summary>Search limits</summary>{snap.coverage.warnings.map((warning:string,i:number)=><p key={i}>{warning}</p>)}</details>}
          </div></article>})}
        {active&&record&&record.status!=='completed'&&!action&&<div className="pending" role="status"><i className="pulse"/>{displayStatus}</div>}
        {active&&record?.status==='completed'&&<p className="sr-only" role="status">completed</p>}
        {record?.status==='recovery_required'&&<p className="status-error" role="status">Recovery review is required before this investigation can continue.</p>}
        {record?.status==='failed'&&<p className="status-error" role="status">The investigation could not finish. {record.error_code==='MODEL_UNAVAILABLE'?'The model service is unavailable.':'Please start a new chat or contact the operator.'}</p>}
        {action&&<section className="box review-card"><div className="boxHead"><h2>{labels[action.type]||'Review required'}</h2></div>{action.question&&<p>{action.question}</p>}{action.type==='remediation_review'&&<p>Your decision is recorded for review. No remediation steps are executed automatically.</p>}{action.message&&<p>{action.message}</p>}{action.warning&&<p>{action.warning}</p>}{action.title&&<h3>{action.title}</h3>}{action.procedure&&<p className="reportText">{action.procedure}</p>}{action.edited_text&&<p className="reportText">{action.edited_text}</p>}{action.supporting_services?.length>0&&<p>Services: {action.supporting_services.join(', ')}</p>}{action.runbook&&<><h3>{action.runbook.title||action.runbook.id}</h3><p>{action.runbook.id} · {action.runbook.risk||'risk not specified'}</p>{Array.isArray(action.runbook.steps)&&<ol>{action.runbook.steps.map((step:string,i:number)=><li key={i}>{step}</li>)}</ol>}</>}{action.report?.text&&<p className="reportText">{action.report.text}</p>}{action.type==='remediation_review'&&String(action.runbook?.risk||'').toLowerCase()==='high'&&<label>Type runbook ID to approve<input aria-label="Runbook ID confirmation" value={confirmation} onChange={e=>setConfirmation(e.target.value)}/></label>}{['clarification','remediation_review','runbook_gap','report_review'].includes(action.type)&&<label>{action.type==='clarification'?'Your answer':'Add a comment or edit'}<textarea aria-label="Decision text" value={response} onChange={e=>setResponse(e.target.value)}/></label>}<div className="actions">{(choices[action.type]||[]).map(([value,label])=><button className={'control '+(value==='approved'||value==='approve'||value==='submit'?'primary':'')} key={value} aria-busy={pendingDecision===value} disabled={decisionDisabled(value)} onClick={()=>review(value)}>{pendingDecision===value?'Submitting…':label}</button>)}</div></section>}
      </div></div><div id="home" className={active ? "" : "wrap"}><div id="intro"><div id="weave"><Weave/></div><h1><label htmlFor="question">What are we investigating?</label></h1></div>
        {error&&<div className="status-error" role="alert">{error}</div>}<form id="composer" onSubmit={e=>{e.preventDefault();ask()}}><textarea id="question" aria-label="Incident question" rows={1} maxLength={8000} value={question} onChange={e=>editQuestion(e.target.value)} placeholder={active?'Ask a follow-up…':'Ask about a service, error, or incident…'} onKeyDown={e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.nativeEvent.isComposing&&!e.repeat){e.preventDefault();ask()}}}/><div className="composeFoot"><span className="context"><Icon name="data"/>{active?'Current investigation':'OCI investigation'}</span>{!active&&<details className="scope-settings"><summary>Time and service</summary><div><label>Incident time<input type="datetime-local" value={time} onChange={e=>setTime(e.target.value)}/></label><label>Service<select value={service} onChange={e=>setService(e.target.value)}><option value="">Choose automatically</option>{config?.services?.map((s:string)=><option key={s}>{s}</option>)}</select></label></div></details>}<button id="send" className="btn btn--primary" type="submit" aria-label="Send" title="Send message" disabled={busy||!question.trim()||(!id&&!config)||(!!id&&record?.status!=='completed')}><Icon name="send"/></button></div></form>
        <div id="suggestions">{starters.map(([text,icon])=><button className="starter" key={text} onClick={()=>{setQuestion(text);document.getElementById('question')?.focus()}}><Icon name={icon}/>{text}<Icon name="right"/></button>)}</div>
      </div></section></main></div>
    <dialog id="sheet" className={dialog==='monitoring'?'monitor-sheet':undefined} aria-labelledby="dialogTitle" ref={sheet} onClose={()=>setDialog('')}><div className="sheetHead"><h2 id="dialogTitle">{dialog==='monitoring'?'Monitoring':dialog==='source'?'Original source':dialog==='search'?'Search chats':dialog==='reports'?'Incident reports':'Investigation report'}</h2><button className="icon" onClick={()=>setDialog('')} aria-label={dialog==='source'?'Close source':'Close'}><Icon name="close"/></button></div><div className="sheetBody">
      {dialog==='monitoring'&&<Monitoring/>}
      {dialog==='source'&&sourcePending&&<p role="status">Loading original record…</p>}{dialog==='source'&&sourceError&&<p role="alert">{sourceError}</p>}{dialog==='source'&&source&&<><h3>{source.message}</h3><dl className="fields">{[['Service',source.service],['Time',source.original_timestamp||source.timestamp],['Level',source.level],['Trace',source.trace_id],['Source',source.source_ref?.object_key],['Line',source.source_ref?.line_number],['Event ID',source.event_id]].filter(([,v])=>v!=null).map(([k,v])=><React.Fragment key={String(k)}><dt>{k}</dt><dd>{String(v)}</dd></React.Fragment>)}</dl>{source.fields&&Object.keys(source.fields).length>0&&<details><summary>Record fields</summary><dl className="fields">{Object.entries(source.fields).map(([k,v])=><React.Fragment key={k}><dt>{nice(k)}</dt><dd>{typeof v==='object'?JSON.stringify(v):String(v)}</dd></React.Fragment>)}</dl></details>}</>}
      {dialog==='search'&&<><label htmlFor="chat-search">Find a conversation</label><input id="chat-search" value={search} onChange={e=>setSearch(e.target.value)} autoFocus/>{items.filter(item=>(item.question||'').toLowerCase().includes(search.toLowerCase())).map(item=><button className="entry" key={item.investigation_id} onClick={()=>{setId(item.investigation_id);setDialog('')}}><Icon name="wave"/><span><b>{item.question||'Investigation'}</b><small>{nice(item.status)}</small></span><Icon name="right"/></button>)}</>}
      {dialog==='reports'&&<>{items.filter(item=>item.report).map(item=><button className="entry" key={item.investigation_id} onClick={()=>{setId(item.investigation_id);setDialog('')}}><Icon name="file"/><span><b>{item.question||'Investigation'}</b><small>{nice(item.status)}</small></span><Icon name="right"/></button>)}{!items.some(item=>item.report)&&<p>No reports yet.</p>}</>}
      {dialog==='report'&&selectedReport&&<>{reportTurns.length>1&&<label>Investigation <select aria-label="Report investigation" value={reportTurn?.turn_id||''} onChange={e=>setReportTurnId(e.target.value)}>{reportTurns.map(turn=><option key={turn.turn_id} value={turn.turn_id}>{turn.question}</option>)}</select></label>}<p className="muted">{nice(reportTurn?.snapshot?.report_review?.decision||'draft')}</p><p className="reportText">{selectedReport.text}</p><div className="refs">{(selectedReport.cited_event_ids||[]).map((eventId:string,i:number)=><button className="cite" key={eventId} onClick={()=>openSource(eventId,reportTurn?.turn_id)}>Source {i+1}</button>)}</div><div className="actions"><a className="control" href={`/api/v1/investigations/${encodeURIComponent(id)}/report.pdf${reportTurn?'?turn_id='+encodeURIComponent(reportTurn.turn_id):''}`} download="PayLoom-incident.pdf">Download PDF</a></div></>}
    </div></dialog>
  </div></div>
}
createRoot(document.getElementById('root')!).render(fromInbox ?
  <ProactiveGraphEntry caseId={caseId} investigationId={entry.get('investigation')}>
    {workspace=><App workspace={workspace}/>}
  </ProactiveGraphEntry> : <App/>);
