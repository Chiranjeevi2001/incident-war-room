import React, { useEffect, useRef, useState } from "react";
import { InvestigationTurn, running, type Turn } from "./InvestigationTurn";
import {
  SessionReport,
  type ReportVersion,
  type SavedReport,
} from "./SessionReport";
import { SourceDialog } from "./SourceDialog";
import type { Source } from "./incidentEvidence";
import type { SessionSummary } from "./IncidentSidebar";
import {
  api,
  errorMessage,
  HttpError,
  type Profile,
  type Room,
  type SessionView,
} from "./sessionNavigation";

type Focus = { turn_id: string; event_id: string; trace_id: string };
type Transcript = { turns: Turn[]; focus?: Focus | null };
type OpenSource = { event: Source; turn: Turn };
type Props = {
  room: Room;
  sid: string;
  view: SessionView;
  version?: number;
  profiles: Profile[];
  model: string;
  onModel: (id: string) => void;
  onReport: (v: number) => void;
  refreshList: () => void;
  onSession: (row: SessionSummary) => void;
  onUnavailable: (sid: string) => void;
};
const starter = "Why did payments fail around 2 a.m.?";

export function SessionWorkspace({
  room,
  sid,
  view,
  version,
  profiles,
  model,
  onModel,
  onReport,
  refreshList,
  onSession,
  onUnavailable,
}: Props) {
  const [transcript, setTranscript] = useState<Transcript | null>(null);
  const [revision, refresh] = useState(0);
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [source, setSource] = useState<OpenSource | null>(null);
  const [error, setError] = useState("");
  const [reportError, setReportError] = useState("");
  const [versions, setVersions] = useState<ReportVersion[]>([]);
  const [report, setReport] = useState<SavedReport | null>(null);
  const [reportReady, setReportReady] = useState(false);
  const [savingFocus, setSavingFocus] = useState(false);
  const alive = useRef(true);
  const attempt = useRef<{
    question: string;
    model: string;
    key: string;
  } | null>(null);
  const phase = useRef("");
  const end = useRef<HTMLDivElement>(null);
  const composer = useRef<HTMLTextAreaElement>(null);
  const turns = transcript?.turns || [];
  const last = turns[turns.length - 1];
  const base = "sessions/" + encodeURIComponent(sid);

  useEffect(() => {
    alive.current = true;
    const sync = () => refresh((r) => r + 1);
    window.addEventListener("focus", sync);
    window.addEventListener("payloom-history-changed", sync);
    return () => {
      alive.current = false;
      window.removeEventListener("focus", sync);
      window.removeEventListener("payloom-history-changed", sync);
    };
  }, []);
  useEffect(() => {
    const request = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function read() {
      try {
        const next = await api<Transcript>(base, { signal: request.signal });
        if (request.signal.aborted) return;
        setTranscript(next);
        const recent = next.turns[next.turns.length - 1];
        const stamp = recent ? recent.id + "/" + recent.status : "empty";
        if (phase.current !== stamp) {
          onSession({
            id: sid,
            title: next.turns[0]?.question || "New session",
            turn_count: next.turns.length,
            updated_at: recent?.created_at || null,
            status: recent?.status || "empty",
            latest_report_version: null,
          });
          if (phase.current) refreshList();
          phase.current = stamp;
        }
        if (running(recent)) timer = setTimeout(read, 400);
      } catch (e) {
        if (request.signal.aborted) return;
        if (e instanceof HttpError && e.status === 404) onUnavailable(sid);
        else setError(errorMessage(e));
      }
    }
    void read();
    return () => {
      request.abort();
      clearTimeout(timer);
    };
  }, [sid, base, revision, onSession, onUnavailable, refreshList]);

  const status = last?.status || "empty";
  useEffect(() => {
    setSource(null);
    if (view !== "report") return;
    const req = new AbortController();
    setReportReady(false);
    setReportError("");
    setReport(null);
    async function readReport() {
      try {
        const data = await api<{ versions: ReportVersion[] }>(
          base + "/reports",
          { signal: req.signal },
        );
        if (req.signal.aborted) return;
        setVersions(data.versions);
        const selected = version ?? data.versions[0]?.version;
        const saved =
          selected === undefined
            ? null
            : await api<SavedReport>(base + "/reports/" + selected, {
                signal: req.signal,
              });
        if (!req.signal.aborted) {
          setReport(saved);
          setReportReady(true);
        }
      } catch (e) {
        if (!req.signal.aborted) setReportError(errorMessage(e));
      }
    }
    void readReport();
    return () => req.abort();
  }, [view, version, base, last?.id, status]);

  useEffect(() => {
    if (view === "chat" && running(last))
      end.current?.previousElementSibling?.scrollIntoView({ block: "start" });
  }, [last?.id, view]);

  async function send() {
    const question = draft.trim();
    if (!question || sending || !transcript || running(last)) return;
    if (
      !attempt.current ||
      attempt.current.question !== question ||
      attempt.current.model !== model
    )
      attempt.current = { question, model, key: crypto.randomUUID() };
    setSending(true);
    setError("");
    try {
      const accepted = await api<Turn>(base + "/turns", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Idempotency-Key": attempt.current.key,
        },
        body: JSON.stringify({ question, model }),
      });
      refreshList();
      if (!alive.current) return;
      attempt.current = null;
      setTranscript(
        (t) =>
          t && {
            ...t,
            turns: [...t.turns.filter((x) => x.id !== accepted.id), accepted],
          },
      );
      setDraft("");
    } catch (e) {
      if (alive.current) setError(errorMessage(e));
    } finally {
      if (alive.current) {
        setSending(false);
        refresh((r) => r + 1);
      }
    }
  }
  async function updateFocus(next?: OpenSource) {
    if (savingFocus) return;
    setSavingFocus(true);
    setError("");
    try {
      await api(
        base + "/focus",
        next
          ? {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                turn_id: next.turn.id,
                event_id: next.event.event_id,
              }),
            }
          : { method: "DELETE" },
      );
      refreshList();
      if (alive.current) {
        setSource(null);
        refresh((r) => r + 1);
      }
    } catch (e) {
      if (alive.current) setError(errorMessage(e));
    } finally {
      if (alive.current) setSavingFocus(false);
    }
  }

  return (
    <>
      {error && <p role="alert">{error}</p>}
      {!transcript && !error && (
        <p className="workspace-notice" role="status">
          Opening conversation…
        </p>
      )}
      {transcript &&
        view === "report" &&
        (reportError ? (
          <p role="alert">{reportError}</p>
        ) : !reportReady ? (
          <p className="workspace-notice" role="status">
            Opening report…
          </p>
        ) : (
          <SessionReport
            versions={versions}
            report={report}
            sessionStatus={status}
            newerAttempt={!!report && last?.id !== report.source_turn_id}
            onVersion={onReport}
            inspect={(event) => {
              const turn = report?.turns.find((t) =>
                t.timeline.includes(event),
              );
              if (turn) setSource({ event, turn });
            }}
          />
        ))}
      {transcript && view === "chat" && (
        <section className="chat">
          <header className="chatHeader">
            <h2>{room.title}</h2>
            <small>
              {room.window_label} · {room.services.length} services
            </small>
          </header>
          <div className="thread">
            {!turns.length && !sending && (
              <div className="empty">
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
            {turns.map((turn) => (
              <InvestigationTurn
                key={turn.id}
                turn={turn}
                inspect={(event) => setSource({ event, turn })}
              />
            ))}
            {sending && (
              <div className="live-status pending-submit" role="status">
                <span className="pulse" />
                Submitting question…
              </div>
            )}
            <div ref={end} />
          </div>
          <div className="composer">
            {transcript.focus && (
              <div className="focus-note">
                Follow-up trace <code>{transcript.focus.trace_id}</code>
                <button
                  type="button"
                  disabled={savingFocus}
                  onClick={() => void updateFocus()}
                >
                  Clear
                </button>
              </div>
            )}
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
                onChange={(e) => onModel(e.target.value)}
              >
                {profiles.map((p) => (
                  <option key={p.id} disabled={!p.available} value={p.id}>
                    {p.label}
                  </option>
                ))}
              </select>
              <button
                className="primary"
                onClick={() => void send()}
                disabled={
                  !draft.trim() || sending || running(last) || savingFocus
                }
              >
                Send ↑
              </button>
            </div>
          </div>
        </section>
      )}
      {source && (
        <SourceDialog
          source={source.event}
          canFocus={source.turn.status === "completed" && !savingFocus}
          onClose={() => setSource(null)}
          onFocus={() => void updateFocus(source)}
        />
      )}
    </>
  );
}
