import { useEffect, useState } from "react";

export type SessionSummary = {
  id: string;
  title: string;
  updated_at: string | null;
  status: string;
  turn_count: number;
  latest_report_version: number | null;
};

type SessionView = "chat" | "report";
type SidebarProps = {
  room?: { id: string; title: string };
  sessions: SessionSummary[];
  selectedId: string;
  view: "rooms" | "agents" | SessionView;
  collapsed: boolean;
  onCollapse: () => void;
  onNavigate: (view: "rooms" | "agents") => void;
  onSelect: (id: string, view: SessionView) => void;
  onCreate: () => void;
  creating: boolean;
  hasMore: boolean;
  onMore: () => void;
};

const dateTime = new Intl.DateTimeFormat("en-GB", {
  day: "numeric",
  month: "short",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
  timeZone: "Asia/Kolkata",
});

function useDisclosure(key: string) {
  const storageKey = `payloom.navigation.${key}`;
  const [open, setOpen] = useState(() => {
    try {
      return sessionStorage.getItem(storageKey) !== "closed";
    } catch {
      return true;
    }
  });
  useEffect(() => {
    try {
      sessionStorage.setItem(storageKey, open ? "open" : "closed");
    } catch {
      // The in-memory control still works when tab storage is disabled.
    }
  }, [open, storageKey]);
  return [open, setOpen] as const;
}

function Caret({ open }: { open: boolean }) {
  return (
    <span className="side-caret" aria-hidden="true">
      {open ? "▾" : "▸"}
    </span>
  );
}

export function IncidentSidebar({
  room,
  sessions,
  selectedId,
  view,
  collapsed,
  onCollapse,
  onNavigate,
  onSelect,
  onCreate,
  creating,
  hasMore,
  onMore,
}: SidebarProps) {
  const [incidentsOpen, setIncidentsOpen] = useDisclosure("incidents");
  const [roomOpen, setRoomOpen] = useDisclosure("room");
  const [foldedSession, setFoldedSession] = useState("");
  useEffect(() => {
    setFoldedSession("");
    if (selectedId && (view === "chat" || view === "report")) {
      setIncidentsOpen(true);
      setRoomOpen(true);
    }
  }, [selectedId, view, setIncidentsOpen, setRoomOpen]);

  const closeMobileNav = () => {
    if (!collapsed && window.matchMedia("(max-width: 720px)").matches)
      onCollapse();
  };
  const go = (to: "rooms" | "agents") => {
    onNavigate(to);
    closeMobileNav();
  };
  const openIncidents = () => {
    if (collapsed) {
      setIncidentsOpen(true);
      setRoomOpen(true);
      onCollapse();
    } else {
      setIncidentsOpen(!incidentsOpen);
    }
  };

  return (
    <aside className="incident-sidebar" aria-label="Workspace sidebar">
      <header>
        <b className="logo" aria-hidden="true">
          P
        </b>
        <strong>PayLoom</strong>
        <button
          type="button"
          title="Toggle navigation"
          aria-label="Toggle navigation"
          aria-expanded={!collapsed}
          onClick={onCollapse}
        >
          ☰
        </button>
      </header>
      <nav className="incident-navigation" aria-label="Incident navigation">
        <button
          type="button"
          className="side-primary"
          title="Incidents"
          aria-label="Incidents"
          aria-expanded={!collapsed && incidentsOpen}
          onClick={openIncidents}
        >
          <span className="side-glyph" aria-hidden="true">
            ▦
          </span>
          {!collapsed && (
            <>
              <span>Incidents</span>
              <Caret open={incidentsOpen} />
            </>
          )}
        </button>
        {!collapsed && incidentsOpen && (
          <div className="side-branch">
            <button
              type="button"
              className="side-link"
              aria-current={view === "rooms" ? "page" : undefined}
              onClick={() => go("rooms")}
            >
              War rooms
            </button>
            {room && (
              <div className="side-room">
                <button
                  type="button"
                  className="side-room-toggle"
                  title={room.title}
                  aria-expanded={roomOpen}
                  onClick={() => setRoomOpen(!roomOpen)}
                >
                  <span>PayLoom / {room.id}</span>
                  <Caret open={roomOpen} />
                </button>
                {roomOpen && (
                  <div className="side-sessions">
                    <button
                      type="button"
                      className="side-create"
                      disabled={creating}
                      onClick={onCreate}
                    >
                      <span aria-hidden="true">＋</span> New session
                    </button>
                    <ul aria-label="Sessions">
                      {sessions.map((session) => {
                        const selected =
                          session.id === selectedId &&
                          (view === "chat" || view === "report");
                        const expanded =
                          selected && foldedSession !== session.id;
                        const timestamp = session.updated_at
                          ? Date.parse(session.updated_at)
                          : NaN;
                        const title = session.title || "Untitled session";
                        return (
                          <li key={session.id}>
                            <button
                              type="button"
                              className={`side-session${selected ? " selected" : ""}`}
                              title={title}
                              aria-expanded={expanded}
                              onClick={() => {
                                if (selected)
                                  setFoldedSession(expanded ? session.id : "");
                                else {
                                  setFoldedSession("");
                                  onSelect(session.id, "chat");
                                }
                              }}
                            >
                              <span className="side-session-name">{title}</span>
                              <Caret open={expanded} />
                              <span className="side-session-meta">
                                {Number.isFinite(timestamp) && (
                                  <time dateTime={session.updated_at!}>
                                    {dateTime.format(timestamp)} IST
                                  </time>
                                )}
                                {["failed", "running", "queued"].includes(
                                  session.status,
                                ) && <span>{session.status}</span>}
                              </span>
                            </button>
                            {expanded && (
                              <div className="side-tabs">
                                {(["chat", "report"] as const).map((dest) => (
                                  <button
                                    type="button"
                                    className="side-link"
                                    key={dest}
                                    aria-current={
                                      view === dest ? "page" : undefined
                                    }
                                    onClick={() => {
                                      onSelect(session.id, dest);
                                      closeMobileNav();
                                    }}
                                  >
                                    {dest === "chat"
                                      ? "Conversation"
                                      : "Final report"}
                                    {dest === "report" &&
                                      session.latest_report_version !==
                                        null && (
                                        <small>
                                          v{session.latest_report_version}
                                        </small>
                                      )}
                                  </button>
                                ))}
                              </div>
                            )}
                          </li>
                        );
                      })}
                    </ul>
                    {hasMore && (
                      <button
                        type="button"
                        className="side-more"
                        onClick={onMore}
                      >
                        Show older sessions
                      </button>
                    )}
                  </div>
                )}
              </div>
            )}
          </div>
        )}
        <button
          type="button"
          className="side-primary"
          title="Agents"
          aria-label="Agents"
          aria-current={view === "agents" ? "page" : undefined}
          onClick={() => go("agents")}
        >
          <span className="side-glyph" aria-hidden="true">
            ◈
          </span>
          {!collapsed && <span>Agents</span>}
        </button>
      </nav>
      <div className="railEnd">
        <b className="dot" /> <span>Local workspace</span>
      </div>
    </aside>
  );
}
