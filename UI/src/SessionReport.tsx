import React, { useMemo } from "react";
import {
  Answer,
  CitedTraces,
  Trigger,
  isCauseQuestion,
  type Turn,
} from "./InvestigationTurn";
import { deriveIncident, type Source } from "./incidentEvidence";

export type ReportVersion = {
  version: number;
  created_at: string | null;
  source_turn_id: string;
};

export type SavedReport = ReportVersion & {
  turns: Turn[];
  decision: string | null;
};

type RecordedTurn = Turn & {
  coverage?: { status: string; warnings?: string[] } | null;
  unknowns?: string[];
};
type Props = {
  versions: ReportVersion[];
  report: SavedReport | null;
  sessionStatus: string;
  newerAttempt: boolean;
  onVersion: (version: number) => void;
  inspect: (event: Source) => void;
};

const stamp = new Intl.DateTimeFormat("en-GB", {
  day: "2-digit",
  month: "short",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  timeZone: "Asia/Kolkata",
  hour12: false,
});
function dateLabel(timestamp?: string | null) {
  const ms = Date.parse(timestamp ?? "");
  return Number.isFinite(ms) ? stamp.format(ms) + " IST" : "";
}

const emptyMessage: Record<string, string> = {
  empty: "Ask a question in this session to start an investigation.",
  queued:
    "The investigation is queued. Its report will appear when a turn finishes with evidence.",
  running:
    "The investigation is in progress. Its report will appear when a turn finishes with evidence.",
  failed:
    "The latest investigation failed before a report was saved. Open the conversation for details.",
  completed:
    "This session has completed without a saved evidence report. Open the conversation to review its outcome.",
};
const newerMessage: Record<string, string> = {
  queued: "A later question is queued.",
  running: "A later investigation is running.",
  failed:
    "A later investigation failed. This report preserves the earlier result.",
  completed: "A later question was answered without a new evidence report.",
};
const coverageNames: Record<string, string> = {
  complete_for_requested_scope:
    "Complete for the requested window and services",
  partial: "Partial",
  unknown: "Unverified",
};

function TurnFindings({
  turn,
  inspect,
}: {
  turn: RecordedTurn;
  inspect: Props["inspect"];
}) {
  const incident = useMemo(
    () => deriveIncident(turn.timeline),
    [turn.timeline],
  );
  const gaps = Array.from(
    new Set([...(turn.unknowns ?? []), ...(turn.coverage?.warnings ?? [])]),
  );
  const trigger = incident.trigger;
  const showTrigger =
    trigger &&
    isCauseQuestion(turn) &&
    turn.timeline.every((e) => e.dataset_id?.startsWith("snapshot-"));
  return (
    <div className="report-findings">
      {turn.answer && <Answer turn={turn} inspect={inspect} />}
      {turn.error && <p className="report-notice">{turn.error}</p>}
      {showTrigger && <Trigger chain={trigger} inspect={inspect} />}
      {turn.timeline.length > 0 && !showTrigger && (
        <CitedTraces refs={incident.traceRefs} inspect={inspect} />
      )}
      {turn.coverage && (
        <p className="report-meta">
          <b>Log coverage</b>{" "}
          {coverageNames[turn.coverage.status] ?? "Unverified"}
        </p>
      )}
      {gaps.length > 0 && (
        <section className="report-gaps">
          <h4>Gaps in the evidence</h4>
          <ul>
            {gaps.map((gap) => (
              <li key={gap}>{gap}</li>
            ))}
          </ul>
        </section>
      )}
      {turn.timeline.length > 0 && (
        <details className="report-records">
          <summary>Source records ({turn.timeline.length})</summary>
          <ol>
            {turn.timeline.map((event) => (
              <li key={event.id}>
                <button
                  type="button"
                  className="ref"
                  onClick={() => inspect(event)}
                  aria-label={`Open ${event.id} from ${event.service}, line ${event.line}`}
                >
                  {event.id}
                </button>
                <span>
                  <strong>{event.service}</strong> · {event.message}
                  <small>
                    {dateLabel(event.timestamp)} · line {event.line}
                  </small>
                </span>
              </li>
            ))}
          </ol>
        </details>
      )}
      {(turn.model_label || turn.elapsed_ms != null) && (
        <div className="report-meta report-run">
          {turn.model_label && <b>{turn.model_label}</b>}
          {turn.model_ms != null && (
            <span>Model {(turn.model_ms / 1000).toFixed(2)} s</span>
          )}
          {turn.elapsed_ms != null && (
            <span>Total {(turn.elapsed_ms / 1000).toFixed(2)} s</span>
          )}
        </div>
      )}
    </div>
  );
}

export function SessionReport({
  versions,
  report,
  sessionStatus,
  newerAttempt,
  onVersion,
  inspect,
}: Props) {
  const latest = versions[0]?.version;
  const earlier = report != null && latest != null && report.version < latest;
  const currentTurn = report?.turns.find(
    (turn) => turn.id === report.source_turn_id,
  );
  const finding =
    report?.turns.slice().reverse().find(isCauseQuestion) ?? currentTurn;
  const followup =
    currentTurn && finding?.id !== currentTurn.id ? currentTurn : undefined;
  const previous =
    report?.turns.filter(
      (turn) => turn.id !== finding?.id && turn.id !== followup?.id,
    ) ?? [];
  return (
    <section className="session-report" aria-labelledby="report-heading">
      <header className="report-header">
        <div>
          <h1 id="report-heading">Final investigation report</h1>
          {report && (
            <p className="report-meta">
              {earlier ? "Earlier version" : "Saved version"} {report.version}
              {report.created_at && dateLabel(report.created_at) && (
                <>
                  {" "}
                  ·{" "}
                  <time dateTime={report.created_at}>
                    {dateLabel(report.created_at)}
                  </time>
                </>
              )}
            </p>
          )}
        </div>
        {versions.length > 1 && (
          <label className="report-picker">
            Version
            <select
              value={report?.version ?? ""}
              onChange={(event) => onVersion(Number(event.target.value))}
            >
              {!report && (
                <option value="" disabled>
                  Select a version
                </option>
              )}
              {versions.map((item) => (
                <option key={item.version} value={item.version}>
                  v{item.version}
                  {item.version === latest ? " · latest" : ""}
                </option>
              ))}
            </select>
          </label>
        )}
      </header>
      {!report ? (
        <p className="report-notice" role="status">
          {versions.length
            ? "Opening the saved report…"
            : (emptyMessage[sessionStatus] ??
              "This session has no saved investigation report yet.")}
        </p>
      ) : (
        <>
          {earlier && (
            <p className="report-notice">
              A newer saved version is available in the version selector.
            </p>
          )}
          {!earlier && newerAttempt && (
            <p className="report-notice">
              {newerMessage[sessionStatus] ??
                "The conversation has continued since this report was saved."}
            </p>
          )}
          <article className="report-card">
            <h2>{finding?.question || "Investigation outcome"}</h2>
            {finding ? (
              <TurnFindings turn={finding} inspect={inspect} />
            ) : (
              <p>The source turn for this version is unavailable.</p>
            )}
          </article>
          {followup && (
            <article className="report-card">
              <h2>Latest follow-up</h2>
              <p>{followup.question}</p>
              <TurnFindings turn={followup} inspect={inspect} />
            </article>
          )}
          <article className="report-card">
            <h2>Remediation decision</h2>
            <p>
              {report.decision ||
                "No remediation decision was recorded in this version."}
            </p>
          </article>
          {previous.length > 0 && (
            <section className="report-history">
              <h2>Earlier questions in this report</h2>
              {previous.map((turn) => (
                <details key={turn.id}>
                  <summary>
                    {turn.question}
                    <small>{turn.status}</small>
                  </summary>
                  <TurnFindings turn={turn} inspect={inspect} />
                </details>
              ))}
            </section>
          )}
        </>
      )}
    </section>
  );
}
