import { createRoot } from "react-dom/client";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  api,
  errorMessage,
  readRoute,
  roomId,
  sessionPath,
  type Profile,
  type Room,
} from "./sessionNavigation";
import type { SessionSummary } from "./IncidentSidebar";
import { running } from "./InvestigationTurn";
import { ChatTurn, type Result, type Citation } from "./ChatEvidence";
import { Icon, Mark } from "./Visuals";
import { Modal, SourceDetails } from "./Dialogs";
import { Composer } from "./Composer";
import { Report } from "./Report";
import { ProactiveInbox } from "./ProactiveInbox";
import "./chat.css";
import "./proactive.css";
import "./workspaceNavigation.css";
import { ProactiveSidebar } from "./ProactiveSidebar";

type Session = {
  id: string;
  turns: Result[];
  room?: Room;
  focus: { trace_id: string } | null;
};
const historyPath = "rooms/" + roomId + "/sessions";
const navigate = (sid = "", report = false, version?: number) => {
  location.hash = sid
    ? sessionPath(sid, report ? "report" : "chat", version)
    : "chat";
};
const today = (stamp: string | null) =>
  stamp && new Date(stamp).toDateString() === new Date().toDateString();

function tabValue(key: string) {
  try {
    return sessionStorage.getItem(key);
  } catch {
    return null;
  }
}

function App() {
  const [route, setRoute] = useState(readRoute);
  const sid = route.sid;
  const proactive = route.view === "proactive";
  const storedRoute = tabValue("payloom.warRoomRoute");
  const manualHash = useRef(storedRoute?.startsWith("#") ? storedRoute : "#chat");
  const inboxHash = useRef("#/proactive");
  if (proactive) inboxHash.current = location.hash;
  else manualHash.current = location.hash || "#chat";
  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [defaultRoom, setRoom] = useState<Room>();
  const [profiles, setProfiles] = useState<Profile[]>([]);
  const [model, setModel] = useState("");
  const [session, setSession] = useState<Session>();
  const [sending, setSending] = useState(false);
  const [drafts, setDrafts] = useState<Record<string, string>>(() => {
    try {
      const saved = JSON.parse(tabValue("payloom.returnDrafts") || "{}");
      return saved && typeof saved === "object" && !Array.isArray(saved) &&
        Object.values(saved).every(value => typeof value === "string") ? saved : {};
    } catch {
      return {};
    }
  });
  const [error, setError] = useState("");
  const [panel, setPanel] = useState("");
  const [query, setQuery] = useState("");
  const [source, inspect] = useState<Citation>();
  const [drawer, setDrawer] = useState(false);
  const [folded, setFolded] = useState(() => tabValue("payloom.sidebar.folded") === "true");
  const [dark, setDark] = useState(
    document.documentElement.dataset.theme === "dark",
  );
  const [revision, setRevision] = useState(0);
  const [listRevision, setListRevision] = useState(0);
  const [saving, setSaving] = useState(false);
  const feed = useRef<HTMLDivElement>(null);
  const attempt = useRef<{ sid: string; body: string; key: string }>();
  const active = session?.id === sid ? session : undefined;
  const room = active?.room ?? defaultRoom;
  const turns = active?.turns || [];
  const last = turns[turns.length - 1];
  const latestFinding = [...turns].reverse().find(t => t.hypotheses?.length);
  const reviews = new Map(turns.filter(t => t.review).map(t => [t.review!.turn_id, t.review]));
  const title = turns[0]?.question || "New chat";
  const hasEvidence = turns.some(
    (t) => t.status === "completed" && t.timeline.length,
  );
  const disabled =
    !room || !model || sending || saving || running(last) || !!(sid && !active);
  const refresh = () => setRevision((n) => n + 1);
  const close = () => {
    setPanel("");
    inspect(undefined);
    setDrawer(false);
  };
  const open = (id = "", report = false) => {
    close();
    navigate(id, report);
  };
  function show(p: string) {
    close();
    setQuery("");
    setPanel(p);
  }

  useEffect(() => {
    const change = () => {
      close();
      setError("");
      setRoute(readRoute());
    };
    const search = (e: KeyboardEvent) => {
      if (
        readRoute().view !== "proactive" &&
        (e.ctrlKey || e.metaKey) &&
        e.key.toLowerCase() === "k" &&
        !document.querySelector("dialog[open]")
      ) {
        e.preventDefault();
        show("search");
      }
      if (e.key === "Escape") setDrawer(false);
    };
    const sync = () => {
      refresh();
      setListRevision((n) => n + 1);
    };
    window.addEventListener("hashchange", change);
    window.addEventListener("keydown", search);
    window.addEventListener("focus", sync);
    return () => {
      window.removeEventListener("hashchange", change);
      window.removeEventListener("keydown", search);
      window.removeEventListener("focus", sync);
    };
  }, []);
  useEffect(() => {
    // Keep an unsent draft within this tab while a case or graph page is open.
    try {
      if (proactive) {
        sessionStorage.setItem("payloom.warRoomRoute", manualHash.current);
        sessionStorage.setItem("payloom.returnDrafts", JSON.stringify(drafts));
      } else {
        sessionStorage.removeItem("payloom.returnDrafts");
      }
    } catch {}
  }, [proactive, drafts]);
  useEffect(() => {
    if (proactive) return;
    const req = new AbortController();
    const options = { signal: req.signal };
    Promise.all([
      api<{ rooms: Room[] }>("rooms", options),
      api<{ profiles: Profile[]; default: string }>("model-profiles", options),
    ])
      .then(([data, choices]) => {
        const next = data.rooms.find((r) => r.id === roomId);
        if (!next) throw Error("Payment room unavailable.");
        setRoom(next);
        setProfiles(choices.profiles);
        let saved = "";
        try {
          saved = localStorage.getItem("payloom.model") || "";
        } catch {}
        setModel(
          choices.profiles.some((p) => p.available && p.id === saved)
            ? saved
            : choices.default,
        );
      })
      .catch((e) => {
        if (!req.signal.aborted) setError(errorMessage(e));
      });
    return () => req.abort();
  }, [proactive]);
  useEffect(() => {
    if (proactive) return;
    const req = new AbortController();
    async function load() {
      const rows: SessionSummary[] = [];
      for (;;) {
        const page = await api<{
          sessions: SessionSummary[];
          has_more: boolean;
        }>(historyPath + "?limit=100&offset=" + rows.length, {
          signal: req.signal,
        });
        rows.push(...page.sessions);
        if (!page.has_more || !page.sessions.length) break;
      }
      if (!req.signal.aborted)
        setSessions([
          ...new Map(
            rows.filter((s) => s.turn_count).map((s) => [s.id, s]),
          ).values(),
        ]);
    }
    load().catch((e) => {
      if (!req.signal.aborted) setError(errorMessage(e));
    });
    return () => req.abort();
  }, [listRevision, proactive]);

  useEffect(() => {
    if (!sid) {
      setSession(undefined);
      return;
    }
    const req = new AbortController();
    let timer: number | undefined;
    async function read() {
      try {
        const value = await api<Session>("sessions/" + sid, {
          signal: req.signal,
        });
        if (req.signal.aborted) return;
        setSession(value);
        if (running(value.turns[value.turns.length - 1]))
          timer = window.setTimeout(read, 750);
      } catch (e) {
        if (!req.signal.aborted) setError(errorMessage(e));
      }
    }
    read();
    return () => {
      req.abort();
      clearTimeout(timer);
    };
  }, [sid, revision]);
  useEffect(() => {
    if (last) setListRevision((n) => n + 1);
  }, [last?.id, last?.status]);
  useLayoutEffect(() => {
    document.title = (proactive ? "Proactive Warroom" : title) + " · PayLoom";
    const el = feed.current?.lastElementChild;
    if (el) el.scrollIntoView({ block: "start" });
  }, [title, last?.id, last?.status, proactive]);
  useLayoutEffect(() => {
    const rail = document.getElementById("rail")!,
      main = document.getElementById("room")!;
    const mq = matchMedia("(max-width:830px)");
    const sync = () => {
      main.inert = drawer && mq.matches;
      rail.inert = !drawer && mq.matches;
      const modeBar = document.querySelector<HTMLElement>(".modeBar");
      if (modeBar) modeBar.inert = drawer && mq.matches;
    };
    sync();
    mq.addEventListener("change", sync);
    return () => mq.removeEventListener("change", sync);
  }, [drawer, proactive]);

  async function send(value: string) {
    const question = value.trim();
    if (disabled || !question) return;
    setSending(true);
    setError("");
    const body = JSON.stringify({ question, model });
    let id = sid;
    try {
      if (!id) {
        const created = await api<{ id: string }>(historyPath, {
          method: "POST",
        });
        id = created.id;
        setDrafts((d) => ({ ...d, "": "", [id]: question }));
        if (readRoute().view !== "proactive" && !readRoute().sid) navigate(id);
      }
      if (attempt.current?.sid !== id || attempt.current.body !== body)
        attempt.current = { sid: id, body, key: crypto.randomUUID() };
      await api("sessions/" + id + "/turns", {
        method: "POST",
        body,
        headers: {
          "Content-Type": "application/json",
          "Idempotency-Key": attempt.current.key,
        },
      });
      attempt.current = undefined;
      setDrafts((d) => (d[id]?.trim() === question ? { ...d, [id]: "" } : d));
      refresh();
      setListRevision((n) => n + 1);
    } catch (e) {
      setError(errorMessage(e));
      refresh();
    } finally {
      setSending(false);
    }
  }
  async function pin(c?: Citation) {
    if (saving) return;
    setSaving(true);
    try {
      await api(
        "sessions/" + sid + "/focus",
        c
          ? {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                turn_id: c.turn.id,
                // An expanded trace may contain lines outside the original answer.
                event_id: c.event.id ? c.event.event_id : c.turn.timeline.find(e => e.trace_id === c.event.trace_id &&
                  e.dataset_id === c.event.dataset_id)?.event_id ?? c.event.event_id,
              }),
            }
          : { method: "DELETE" },
      );
      close();
      refresh();
      if (route.view === "report") navigate(sid);
    } finally {
      setSaving(false);
    }
  }
  const theme = (
    <button
      type="button"
      className="icon themeToggle"
      aria-label={dark ? "Switch to light mode" : "Switch to dark mode"}
      onClick={() => {
        const name = dark ? "light" : "dark";
        setDark(!dark);
        document.documentElement.dataset.theme = name;
        try {
          localStorage.setItem("payloom.theme", name);
        } catch {}
      }}
    >
      <Icon name={dark ? "sun" : "moon"} />
    </button>
  );
  const toggle = () => {
    if (matchMedia("(max-width:830px)").matches) {
      setDrawer(!drawer);
    } else {
      setFolded(!folded);
      try { sessionStorage.setItem("payloom.sidebar.folded", String(!folded)); } catch {}
    }
    if (proactive) {
      requestAnimationFrame(() => {
        const rail = document.getElementById("rail");
        const button = rail?.getClientRects().length
          ? rail.querySelector<HTMLButtonElement>('[aria-label="Close sidebar"]')
          : document.querySelector<HTMLButtonElement>(".proOpenRail");
        button?.focus();
      });
    }
  };
  const filtered = sessions.filter((s) =>
    panel === "reports"
      ? s.latest_report_version
      : s.title.toLowerCase().includes(query.toLowerCase()),
  );
  const tab = route.tab || "runs";
  const modeSwitch = (
    <div className={"workspaceModes modeBar" + (folded ? " railFolded" : "")}>
      {proactive && <button className="icon proOpenRail" type="button" aria-label="Open sidebar" aria-controls="rail" onClick={toggle}><Icon name="panel" /></button>}
      <div className="modeBrand"><Mark />PayLoom</div><span aria-hidden="true">/</span>
      <label className="modePicker">
        <select aria-label="Workspace mode" value={proactive ? "proactive" : "war"}
          onChange={event => { location.hash = event.target.value === "war" ? manualHash.current : inboxHash.current; }}>
          <option value="war">War Room</option>
          <option value="proactive">Proactive Warroom</option>
        </select><Icon name="down"/>
      </label>
      {proactive && theme}
    </div>
  );
  return <div className="workspaceShell">{modeSwitch}{proactive ?
    <ProactiveInbox caseId={route.caseId} tab={tab} renderWorkspace={(navigation, content) => (
      <div id="layout" className={["proLayout", folded && "folded", drawer && "drawer"].filter(Boolean).join(" ")}>
        <ProactiveSidebar navigation={navigation} tab={tab} caseId={route.caseId} close={toggle} onNavigate={() => setDrawer(false)} />
        <button id="scrim" aria-label="Dismiss sidebar" onClick={toggle} />
        <div id="room">{content}</div>
      </div>
    )} /> : (
    <div
      id="layout"
      className={[
        !sid && "landing",
        folded && "folded",
        drawer && "drawer",
        hasEvidence && "wideAnswer",
      ]
        .filter(Boolean)
        .join(" ")}
    >
      <aside id="rail" aria-label="Chat sidebar">
        <div className="brandRow">
          <div className="brand">
            <Mark />
            PayLoom
          </div>
          {theme}
          <button className="icon" aria-label="Close sidebar" onClick={toggle}>
            <Icon name="panel" />
          </button>
        </div>
        <nav aria-label="Workspace">
          <button
            className="navAction new"
            onClick={() => {
              setDrafts((d) => ({ ...d, "": "" }));
              open();
            }}
          >
            <Icon name="edit" />
            New chat
          </button>
          <button className="navAction" onClick={() => show("search")}>
            <Icon name="search" />
            Search chats<kbd>⌘ K</kbd>
          </button>
        </nav>
        <div className="sectionLabel">Sessions</div>
        <div id="threads" aria-label="Previous sessions">
          {!sessions.length && (
            <p className="muted">Your chats will appear here.</p>
          )}
          {["Today", "Earlier"].map((name, i) => {
            const rows = sessions.filter(
              (s) => !!today(s.updated_at) === (i === 0),
            );
            return rows.length ? (
              <div key={name}>
                <div className="groupName">{name}</div>
                {rows.map((s) => (
                  <div
                    className={"thread" + (sid === s.id ? " active" : "")}
                    key={s.id}
                  >
                    <button
                      className="threadName"
                      title={s.title}
                      aria-current={sid === s.id ? "page" : undefined}
                      onClick={() => open(s.id)}
                    >
                      <Icon
                        name={
                          /trace|checkout/i.test(s.title)
                            ? "branch"
                            : /impact|outage/i.test(s.title)
                              ? "bars"
                              : "wave"
                        }
                      />
                      <span>{s.title}</span>
                    </button>
                    {s.latest_report_version && (
                      <button
                        className="icon more"
                        aria-label={"Report for " + s.title}
                        onClick={() => open(s.id, true)}
                      >
                        <Icon name="file" />
                      </button>
                    )}
                  </div>
                ))}
              </div>
            ) : null;
          })}
        </div>
        <button className="navAction saved" onClick={() => show("reports")}>
          <Icon name="file" />
          Incident reports
        </button>
      </aside>
      <button id="scrim" aria-label="Dismiss sidebar" onClick={toggle} />
      <div id="room">
        <header className="topbar nav">
          <button
            id="toggle"
            className="icon"
            aria-label="Open sidebar"
            onClick={toggle}
          >
            <Icon name="panel" />
          </button>
          <span className="roomIcon">
            <Icon name="wave" />
          </span>
          <span id="title">{title}</span>
          <div className="spacer" />
          {hasEvidence && (
            <button
              className="plain"
              id="reportButton"
              onClick={() => open(sid, true)}
            >
              <Icon name="file" />
              Report
            </button>
          )}
          {theme}
        </header>
        <main>
          <section
            className="hero chatScene"
            aria-label="Incident investigation"
          >
            <div id="scroll">
              <div
                id="feed"
                ref={feed}
                role="log"
                aria-label="Conversation"
                aria-live="polite"
              >
                {turns.map((turn) => (
                  <ChatTurn
                    retry={
                      turn === last && !disabled
                        ? () => send(turn.question)
                        : undefined
                    }
                    review={{ sid, disabled, refresh, decision: reviews.get(turn.id), superseded: latestFinding !== turn }}
                    key={turn.id}
                    turn={turn}
                    open={inspect}
                    scope={() => show("scope")}
                  />
                ))}
                {sid && !turns.length && !error && (
                  <div className="pending">
                    {sending
                      ? "Sending question…"
                      : active
                        ? "Ask a question to begin."
                        : "Opening chat…"}
                  </div>
                )}
              </div>
            </div>
            <Composer
              landing={!sid}
              profiles={profiles}
              model={model}
              choose={(m) => {
                setModel(m);
                try {
                  localStorage.setItem("payloom.model", m);
                } catch {}
              }}
              focus={active?.focus?.trace_id}
              clear={() => pin().catch((e) => setError(errorMessage(e)))}
              disabled={disabled}
              send={send}
              draft={drafts[sid] || ""}
              edit={(v) => setDrafts((d) => ({ ...d, [sid]: v }))}
            />
          </section>
        </main>
      </div>
      {error && (
        <div id="notice" role="alert">
          {error}{" "}
          <button
            className="tiny"
            onClick={() => {
              if (!room) location.reload();
              else {
                setError("");
                refresh();
                setListRevision((n) => n + 1);
              }
            }}
          >
            Reconnect
          </button>
          <button
            className="icon"
            aria-label="Dismiss"
            onClick={() => setError("")}
          >
            <Icon name="close" />
          </button>
        </div>
      )}
      {source ? (
        <SourceDetails
          source={source}
          close={() => inspect(undefined)}
          pin={() => pin(source)}
        />
      ) : panel === "scope" && room ? (
        <Modal title="Payment logs" close={close}>
          <h3>
            {room.id} · {room.title}
          </h3>
          <p>{room.window_label}</p>
          <p>{room.dataset_label}</p>
          <div className="refs">
            {room.services.map((s) => (
              <code className="cite" key={s}>
                {s}
              </code>
            ))}
          </div>
        </Modal>
      ) : panel ? (
        <Modal
          title={panel === "search" ? "Search chats" : "Incident reports"}
          close={close}
        >
          {panel === "search" && (
            <>
              <label htmlFor="query">Search by title</label>
              <input
                id="query"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && filtered[0]) open(filtered[0].id);
                }}
              />
            </>
          )}
          {filtered.map((s) => (
            <button
              className="entry"
              key={s.id}
              onClick={() => open(s.id, panel === "reports")}
            >
              <Icon name={panel === "reports" ? "file" : "message"} />
              <span>
                <b>{s.title}</b>
                <small>
                  {panel === "reports"
                    ? "Version " + s.latest_report_version
                    : s.turn_count +
                      (s.turn_count === 1 ? " question" : " questions")}
                </small>
              </span>
              <Icon name="right" />
            </button>
          ))}
          {!filtered.length && (
            <p className="muted">
              {panel === "reports"
                ? "Reports appear after an answer with evidence."
                : "No matching chats."}
            </p>
          )}
        </Modal>
      ) : (
        route.view === "report" &&
        room && (
          <Report
            key={sid + ":" + route.version}
            sid={sid}
            room={room}
            version={route.version}
            close={() => navigate(sid)}
            select={(v) => navigate(sid, true, v)}
            inspect={inspect}
          />
        )
      )}
    </div>
  )}</div>;
}
createRoot(document.getElementById("root")!).render(<App />);
