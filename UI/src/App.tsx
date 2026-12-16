import React, { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { InvestigationTurn, running, type Turn } from "./InvestigationTurn";
import type { Source } from "./incidentEvidence";

type Room = {
  id: string;
  title: string;
  summary: string;
  services: string[];
  window_label: string;
  dataset_label: string;
};
type Profile = {
  id: string;
  label: string;
  available: boolean;
  detail: string;
};

async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch("/api/v1/" + path, init);
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    throw Error(payload.detail || "Could not load investigation.");
  }
  return response.json();
}
const starter = "Why did payments fail around 2 a.m.?";
const names = {
  "Incident Commander": "Choose the incident window and services.",
  "Evidence Retriever": "Find related source records in the selected dataset.",
  "Timeline Builder": "Order original records and join trace IDs.",
  "Answer composer": "Compose a response from the evidence.",
  "Citation check": "Validate references against the timeline.",
};
function App() {
  const [room, setRoom] = useState<Room>(),
    [profiles, setProfiles] = useState<Profile[]>([]),
    [model, setModel] = useState("");
  const [sid, setSid] = useState(""),
    [turns, setTurns] = useState<Turn[]>([]),
    [view, setView] = useState("rooms"),
    [collapsed, collapse] = useState(
      () => window.matchMedia("(max-width:720px)").matches,
    );
  const [draft, setDraft] = useState(""),
    [busy, setBusy] = useState(false),
    [submitting, setSubmitting] = useState(false),
    [error, setError] = useState(""),
    [source, setSource] = useState<Source | null>(null);
  const end = useRef<HTMLDivElement>(null),
    composer = useRef<HTMLTextAreaElement>(null),
    dialog = useRef<HTMLDialogElement>(null);
  const last = turns[turns.length - 1];
  useEffect(() => {
    Promise.all([
      api<{ rooms: Room[] }>("rooms"),
      api<{ profiles: Profile[]; default: string }>("model-profiles"),
    ])
      .then(([r, m]) => {
        setRoom(r.rooms[0]);
        setProfiles(m.profiles);
        setModel(m.default);
        const existing = sessionStorage.getItem("payloom.inc001");
        if (existing) {
          setSid(existing);
          if (location.hash === "#chat") setView("chat");
        }
      })
      .catch((e) => setError(e.message));
  }, []);
  useEffect(() => {
    if (!sid) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    const read = async () => {
      try {
        const r = await api<{ turns: Turn[] }>("sessions/" + sid);
        if (stopped) return;
        setTurns(r.turns);
        if (running(r.turns[r.turns.length - 1])) timer = setTimeout(read, 350);
      } catch (e) {
        if (!stopped) setError((e as Error).message);
      }
    };
    void read();
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [sid, last?.id, last?.status]);
  useEffect(() => {
    if (source) dialog.current?.showModal();
    else dialog.current?.close();
  }, [source]);
  async function enter(fresh = false) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      if (!sid || fresh) {
        const r = await api<{ id: string }>("rooms/INC-001/sessions", {
          method: "POST",
        });
        setTurns([]);
        setSid(r.id);
        sessionStorage.setItem("payloom.inc001", r.id);
      }
      setView("chat");
      location.hash = "chat";
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  async function send() {
    const q = draft.trim();
    if (!q || busy || running(last)) return;
    setBusy(true);
    setSubmitting(true);
    setError("");
    try {
      const t = await api<Turn>("sessions/" + sid + "/turns", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Idempotency-Key": crypto.randomUUID(),
        },
        body: JSON.stringify({ question: q, model }),
      });
      setTurns((curr) => [...curr.filter((item) => item.id !== t.id), t]);
      setDraft("");
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setSubmitting(false);
      setBusy(false);
    }
  }
  useEffect(() => {
    if (submitting || (last && running(last))) {
      const visibleTurn = end.current?.previousElementSibling;
      visibleTurn?.scrollIntoView({ block: "start", behavior: "auto" });
    }
  }, [submitting, last?.id]);
  function nav(to: string) {
    setView(to);
    location.hash = to;
  }
  return (
    <div className={"shell " + (collapsed ? "collapsed" : "")}>
      <aside>
        <header>
          <b className="logo">P</b>
          <strong>PayLoom</strong>
          <button
            title="Toggle navigation"
            aria-label="Toggle navigation"
            aria-expanded={!collapsed}
            onClick={() => collapse(!collapsed)}
          >
            ☰
          </button>
        </header>
        <div className="navLabel">WORKSPACE</div>
        {[
          ["rooms", "▦", "War rooms"],
          ["chat", "◌", "Investigation"],
          ["agents", "◈", "Agents"],
        ].map(([item, icon, label]) => (
          <button
            key={item}
            title={label}
            className={"nav " + (view === item ? "active" : "")}
            disabled={item === "chat" && !sid}
            onClick={() => nav(item)}
          >
            <i>{icon}</i>
            <span>{label}</span>
          </button>
        ))}
        <div className="railEnd">
          <b className="dot" /> <span>Local workspace</span>
        </div>
      </aside>
      <main>
        <div className="bar">
          <strong>Incident operations</strong>
          <span>/</span>
          {view === "rooms"
            ? "War rooms"
            : view === "agents"
              ? "Agents"
              : "INC-001"}
          <b>PayLoom</b>
        </div>
        {error && <div role="alert">{error}</div>}
        {view === "rooms" && (
          <section className="landing">
            <div className="kicker">INCIDENT OPERATIONS</div>
            <h1>War rooms</h1>
            <p className="intro">
              Open an incident to investigate its timeline and inspect the
              evidence.
            </p>
            {room && (
              <article className="room">
                <div className="roomTop">
                  <span className="tag">{room.id}</span>
                  <span className="status">● Open</span>
                </div>
                <h2>{room.title}</h2>
                <p>{room.summary}</p>
                <div className="window">{room.window_label}</div>
                <div className="services">
                  {room.services.map((s) => (
                    <code key={s}>{s}</code>
                  ))}
                </div>
                <footer>
                  <small>{room.dataset_label}</small>
                  <button
                    className="primary"
                    disabled={busy}
                    onClick={() => enter()}
                  >
                    Enter room →
                  </button>
                </footer>
              </article>
            )}
          </section>
        )}
        {view === "agents" && (
          <section className="landing">
            <div className="kicker">INVESTIGATION</div>
            <h1>Agents and tools</h1>
            {Object.entries(names).map(([name, label]) => (
              <article className="role" key={name}>
                <strong>{name}</strong>
                <p>{label}</p>
              </article>
            ))}
          </section>
        )}
        {view === "chat" && room && (
          <section className="chat">
            <div className="chatHeader">
              <span className="tag">{room.id}</span>
              <span className="status">● Open</span>
              <button
                className="new"
                onClick={() => enter(true)}
                disabled={busy || running(last)}
              >
                New chat
              </button>
              <h2>{room.title}</h2>
              <small>
                {room.window_label} · {room.services.length} services
              </small>
            </div>
            <div className="thread">
              {!turns.length && !submitting && (
                <div className="empty">
                  <div className="kicker">INVESTIGATION CHAT</div>
                  <h2>Where should we start?</h2>
                  <p>Ask about the incident or follow a payment trace.</p>
                  <button
                    className="suggest"
                    onClick={() => {
                      setDraft(starter);
                      composer.current?.focus();
                    }}
                  >
                    {starter} ↗
                  </button>
                </div>
              )}
              {turns.map((t) => (
                <InvestigationTurn key={t.id} turn={t} inspect={setSource} />
              ))}
              {submitting && (
                <div className="live-status pending-submit" role="status">
                  <span className="pulse" />
                  <b>Submitting question…</b>
                </div>
              )}
              <div ref={end} />
            </div>
            <div className="composer">
              <textarea
                ref={composer}
                aria-label="Incident question"
                placeholder="Ask about this incident…"
                value={draft}
                maxLength={2000}
                onChange={(e) => setDraft(e.target.value)}
                onKeyDown={(e) => {
                  if (
                    e.key === "Enter" &&
                    !e.shiftKey &&
                    !e.nativeEvent.isComposing
                  ) {
                    e.preventDefault();
                    void send();
                  }
                }}
              />
              <div>
                <select
                  aria-label="Chat model"
                  value={model}
                  onChange={(e) => setModel(e.target.value)}
                >
                  {profiles.map((p) => (
                    <option key={p.id} disabled={!p.available} value={p.id}>
                      {p.label}
                    </option>
                  ))}
                </select>
                <button
                  className="primary"
                  onClick={send}
                  disabled={!draft.trim() || busy || running(last)}
                >
                  Send ↑
                </button>
              </div>
            </div>
          </section>
        )}
      </main>
      <dialog
        ref={dialog}
        aria-label="Original log record"
        onCancel={() => setSource(null)}
      >
        {source && (
          <>
            <button className="new" onClick={() => setSource(null)}>
              Close
            </button>
            <div className="kicker">SOURCE RECORD · {source.id}</div>
            <h2>{source.service}</h2>
            <p>{source.message}</p>
            <dl>
              {Object.entries({
                Time: source.timestamp,
                Level: source.level,
                "Trace ID": source.trace_id,
                Relationship:
                  (
                    {
                      prior_change: "Earlier change on a separate trace",
                      same_trace: "Shared request trace",
                      impact_metric: "Service-wide measurement",
                      observation: "Original observation",
                    } as Record<string, string>
                  )[source.relation] || source.relation,
                Object: source.source,
                Line: source.line,
                "Event ID": source.event_id,
              }).map(([k, v]) => (
                <React.Fragment key={k}>
                  <dt>{k}</dt>
                  <dd>{v}</dd>
                </React.Fragment>
              ))}
            </dl>
            <pre>{JSON.stringify(source.fields, null, 2)}</pre>
          </>
        )}
      </dialog>
    </div>
  );
}
createRoot(document.getElementById("root")!).render(<App />);
