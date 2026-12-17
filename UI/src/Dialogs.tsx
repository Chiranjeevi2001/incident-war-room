import { useEffect, useRef, useState, type ReactNode } from "react";
import { Icon } from "./Visuals";
import type { Citation } from "./ChatEvidence";
import { label } from "./ChatEvidence";

export function Modal({
  title,
  close,
  action,
  children,
}: {
  title: string;
  close: () => void;
  action?: ReactNode;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    dialog.querySelector<HTMLInputElement>("input")?.focus();
    return () => dialog.close();
  }, []);
  return (
    <dialog
      ref={ref}
      id="sheet"
      aria-label={title}
      onCancel={close}
      onClick={(e) => {
        const r = e.currentTarget.getBoundingClientRect();
        if (
          e.target === e.currentTarget &&
          (e.clientX < r.left ||
            e.clientX > r.right ||
            e.clientY < r.top ||
            e.clientY > r.bottom)
        )
          close();
      }}
    >
      <div className="sheetHead">
        <h2>{title}</h2>
        {action}
        <button aria-label="Close" className="icon" onClick={close}>
          <Icon name="close" />
        </button>
      </div>
      <div className="sheetBody">{children}</div>
    </dialog>
  );
}

export function SourceDetails({
  source,
  close,
  pin,
}: {
  source: Citation;
  close: () => void;
  pin: () => Promise<void>;
}) {
  const e = source.event;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function save() {
    setBusy(true);
    try {
      await pin();
    } catch (err) {
      setError(String(err));
      setBusy(false);
    }
  }
  return (
    <Modal title="Original log line" close={close}>
      <p className="muted">
        {e.id && e.id + " · "}{label(e)} · {e.level}
      </p>
      <h3>{e.message}</h3>
      <p>{e.timestamp}</p>
      <dl className="fields">
        {Object.entries({ ...e.fields, trace_id: e.trace_id }).flatMap(
          ([k, v]) => [
            <dt key={k}>{k}</dt>,
            <dd key={k + "-value"}>
              {typeof v === "string" ? v : JSON.stringify(v)}
            </dd>,
          ],
        )}
      </dl>
      <details>
        <summary>Event ID and source details</summary>
        <pre>
          {JSON.stringify(
            {
              event_id: e.event_id,
              dataset_id: e.dataset_id,
              object_key: e.source,
              line_number: e.line,
            },
            null,
            2,
          )}
        </pre>
      </details>
      <div className="actions">
        {e.trace_id && (
          <button className="control primary" disabled={busy} onClick={save}>
            Use this trace
          </button>
        )}
        <button
          className="control"
          onClick={() =>
            navigator.clipboard.writeText(e.event_id).then(
              () => setError("Copied event ID."),
              () => setError("Copy the ID from source details."),
            )
          }
        >
          Copy event ID
        </button>
      </div>
      {error && <p role="status">{error}</p>}
    </Modal>
  );
}
