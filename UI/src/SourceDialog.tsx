import React, { useEffect, useRef } from "react";
import type { Source } from "./incidentEvidence";

export function SourceDialog({
  source,
  canFocus,
  onClose,
  onFocus,
}: {
  source: Source;
  canFocus: boolean;
  onClose: () => void;
  onFocus: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    dialog.current?.showModal();
  }, []);
  return (
    <dialog ref={dialog} aria-label="Original log record" onCancel={onClose}>
      {source && (
        <>
          <button className="new" onClick={onClose}>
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
          {canFocus && source.trace_id && (
            <button className="primary" type="button" onClick={onFocus}>
              Use this trace for follow-ups
            </button>
          )}
        </>
      )}
    </dialog>
  );
}
