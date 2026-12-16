import React, { useCallback, useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { IncidentSidebar, type SessionSummary } from "./IncidentSidebar";
import { AgentsGuide } from "./AgentsGuide";
import { SessionWorkspace } from "./SessionWorkspace";
import {
  api,
  errorMessage,
  readRoute,
  sessionPath,
  type Profile,
  type Room,
  type SessionView,
} from "./sessionNavigation";
import "./style.css";
import "./sidebar.css";
import "./sessionReport.css";
import "./workspace.css";

const pageSize = 40;
type SessionPage = { sessions: SessionSummary[]; has_more: boolean };

function App() {
  const [room, setRoom] = useState<Room>();
  const [profiles, setProfiles] = useState<Profile[]>([]);
  const [model, setModel] = useState("");
  const [route, setRoute] = useState(readRoute);
  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [resumeSession, setResumeSession] = useState<SessionSummary | null>(null);
  const [activeSummary, setActiveSummary] = useState<SessionSummary | null>(
    null,
  );
  const [hasMore, setHasMore] = useState(false);
  const [pageCount, setPageCount] = useState(1);
  const [listRevision, setListRevision] = useState(0);
  const [error, setError] = useState("");
  const [listError, setListError] = useState("");
  const [creating, setCreating] = useState(false);
  const [collapsed, setCollapsed] = useState(() => {
    try {
      const value = sessionStorage.getItem("payloom.sidebar.collapsed");
      if (value !== null) return value === "true";
    } catch {
      /* Use the viewport default. */
    }
    return window.matchMedia("(max-width:720px)").matches;
  });
  const channel = useRef<BroadcastChannel | null>(null);
  const { view, sid } = route;
  const onLanding = view === "rooms";
  const select = (id: string, to: SessionView, version?: number) => {
    setError("");
    location.hash = sessionPath(id, to, version);
  };
  const refreshList = useCallback(() => {
    setListRevision((n) => n + 1);
    channel.current?.postMessage("refresh");
  }, []);
  const unavailable = useCallback(
    (id: string) => {
      // A stale request for the previous session must not change the current screen.
      if (readRoute().sid !== id) return;
      setActiveSummary(null);
      setResumeSession((s) => s?.id === id ? null : s);
      setSessions((rows) => rows.filter((s) => s.id !== id));
      setError(
        "This session is unavailable for the current browser or dataset.",
      );
      location.hash = "rooms";
      refreshList();
    },
    [refreshList],
  );

  useEffect(() => {
    const change = () => {
      const next = readRoute();
      if (next.view !== "rooms") setResumeSession(null);
      setRoute(next);
    };
    const sync = () => setListRevision((n) => n + 1);
    window.addEventListener("hashchange", change);
    window.addEventListener("focus", sync);
    if ("BroadcastChannel" in window) {
      channel.current = new BroadcastChannel("payloom.history");
      channel.current.onmessage = () => {
        sync();
        window.dispatchEvent(new Event("payloom-history-changed"));
      };
    }
    return () => {
      window.removeEventListener("hashchange", change);
      window.removeEventListener("focus", sync);
      channel.current?.close();
      channel.current = null;
    };
  }, []);
  useEffect(() => {
    const req = new AbortController();
    Promise.all([
      api<{ rooms: Room[] }>("rooms", { signal: req.signal }),
      api<{ profiles: Profile[]; default: string }>("model-profiles", {
        signal: req.signal,
      }),
    ])
      .then(([r, m]) => {
        if (!req.signal.aborted) {
          setRoom(r.rooms[0]);
          setProfiles(m.profiles);
          setModel(m.default);
        }
      })
      .catch((e) => {
        if (!req.signal.aborted) setError(errorMessage(e));
      });
    return () => req.abort();
  }, []);
  useEffect(() => {
    if (!room) return;
    const req = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function load(roomId: string) {
      const readPage = (offset: number, limit: number) =>
        api<SessionPage>(
          `rooms/${roomId}/sessions?offset=${offset}&limit=${limit}`,
          { signal: req.signal },
        );
      const rows = new Map<string, SessionSummary>();
      let more = false;
      try {
        for (let page = 0; page < pageCount; page++) {
          const data = await readPage(page * pageSize, pageSize);
          data.sessions.forEach((s) => rows.set(s.id, s));
          more = data.has_more;
          if (!more) break;
        }
        if (req.signal.aborted) return;
        const list = [...rows.values()];
        setSessions(list);
        setHasMore(more);
        setListError("");
        if (onLanding) {
          let previous = list.find((s) => s.turn_count > 0);
          // A page of recent, empty sessions can hide the last real conversation.
          let offset = pageCount * pageSize;
          while (!previous && more) {
            const data = await readPage(offset, 100);
            previous = data.sessions.find((s) => s.turn_count > 0);
            more = data.has_more && data.sessions.length > 0;
            offset += data.sessions.length;
          }
          if (req.signal.aborted) return;
          setResumeSession(previous ?? null);
        }
        if (list.some((s) => s.status === "running" || s.status === "queued"))
          timer = setTimeout(() => void load(roomId), 1800);
      } catch (e) {
        if (!req.signal.aborted) setListError(errorMessage(e));
      }
    }
    void load(room.id);
    return () => {
      req.abort();
      clearTimeout(timer);
    };
  }, [room, pageCount, listRevision, onLanding]);

  async function createSession() {
    if (!room || creating) return;
    const startHash = location.hash;
    setCreating(true);
    setError("");
    try {
      const open = () =>
        api<{ id: string }>(`rooms/${room.id}/sessions`, { method: "POST" });
      const r = navigator.locks
        ? await navigator.locks.request("payloom-create-session", open)
        : await open();
      refreshList();
      if (location.hash === startHash) {
        select(r.id, "chat");
        if (window.matchMedia("(max-width:720px)").matches) setCollapsed(true);
      }
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setCreating(false);
    }
  }
  function toggleNavigation() {
    const next = !collapsed;
    setCollapsed(next);
    try {
      sessionStorage.setItem("payloom.sidebar.collapsed", String(next));
    } catch {
      /* Use tab memory. */
    }
  }
  const sidebarRows =
    activeSummary &&
    activeSummary.id === sid &&
    !sessions.some((s) => s.id === sid)
      ? [activeSummary, ...sessions]
      : sessions;
  return (
    <div className={"shell " + (collapsed ? "collapsed" : "")}>
      <IncidentSidebar
        room={room}
        sessions={sidebarRows}
        selectedId={sid}
        view={view}
        collapsed={collapsed}
        onCollapse={toggleNavigation}
        onNavigate={(to) => {
          setError("");
          location.hash = to;
        }}
        onSelect={(id, to) => {
          setError("");
          select(id, to);
        }}
        onCreate={() => void createSession()}
        creating={creating}
        hasMore={hasMore}
        onMore={() => setPageCount((n) => n + 1)}
      />
      <main>
        <div className="bar">
          <strong>Incident operations</strong>
          <span>/</span>
          {view === "rooms"
            ? "War rooms"
            : view === "agents"
              ? "Agents"
              : view === "report"
                ? "Final report"
                : "Conversation"}
          <b>PayLoom</b>
        </div>
        {error && <div role="alert">{error}</div>}
        {listError && (
          <div role="alert">
            {listError} <button onClick={refreshList}>Reload sessions</button>
          </div>
        )}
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
                  <div className="session-actions">
                    <button
                      className="primary"
                      disabled={creating}
                      onClick={() => void createSession()}
                    >
                      {creating ? "Starting session…" : "Start new session"}
                    </button>
                    <button
                      className="resume-session"
                      disabled={creating || !resumeSession}
                      title={resumeSession?.title ?? "Available after your first question"}
                      onClick={() => resumeSession && select(resumeSession.id, "chat")}
                    >
                      Resume previous
                    </button>
                  </div>
                </footer>
                {resumeSession && (
                  <small className="resume-title">Previous conversation · {resumeSession.title}</small>
                )}
              </article>
            )}
          </section>
        )}
        {view === "agents" && (
          <AgentsGuide
            room={room}
            profiles={profiles}
            recentSession={activeSummary?.turn_count ? activeSummary : sessions.find((s) => s.turn_count > 0)}
          />
        )}
        {room && sid && (view === "chat" || view === "report") && (
          <SessionWorkspace
            key={sid}
            room={room}
            sid={sid}
            view={view}
            version={route.version}
            profiles={profiles}
            model={model}
            onModel={setModel}
            onReport={(v) => select(sid, "report", v)}
            onSession={setActiveSummary}
            onUnavailable={unavailable}
            refreshList={refreshList}
          />
        )}
      </main>
    </div>
  );
}
createRoot(document.getElementById("root")!).render(<App />);
