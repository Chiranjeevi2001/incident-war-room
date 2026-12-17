import { useEffect, useRef, useState } from "react";
import { Modal } from "./Dialogs";
import { Icon } from "./Visuals";
import { label, type Citation } from "./ChatEvidence";
import type { ReportVersion, SavedReport } from "./SessionReport";
import { api, errorMessage, type Room } from "./sessionNavigation";

type Props = {
  sid: string;
  version?: number;
  room: Room;
  inspect: (c: Citation) => void;
  close: () => void;
  select: (v: number) => void;
};
export function Report({ sid, version, room, inspect, close, select }: Props) {
  const [versions, setVersions] = useState<ReportVersion[]>([]);
  const [records, setRecords] = useState<Citation[]>([]);
  const [url, setUrl] = useState("");
  const [message, setMessage] = useState("Preparing PDF…");
  const [zoom, toggle] = useState(false);
  const [number, setNumber] = useState(1);
  const [total, setTotal] = useState(0);
  const host = useRef<HTMLDivElement>(null);
  const doc = useRef<import("pdfjs-dist").PDFDocumentProxy>();
  const selected = version ?? versions[0]?.version;
  useEffect(() => {
    const req = new AbortController();
    const { signal } = req;
    let link = "";
    async function load() {
      const path = "sessions/" + sid + "/reports";
      const list = await api<{ versions: ReportVersion[] }>(path, { signal });
      setVersions(list.versions);
      const v = version ?? list.versions[0]?.version;
      if (!v) throw Error("No saved report for this conversation.");
      const saved = await api<SavedReport>(path + "/" + v, { signal });
      const byId = new Map<string, Citation>();
      for (const turn of saved.turns)
        if (turn.status === "completed") {
          for (const event of turn.timeline)
            byId.set(event.dataset_id + "/" + event.event_id, { turn, event });
        }
      const rows = [...byId.values()].sort(
        (a, b) =>
          Date.parse(a.event.timestamp) - Date.parse(b.event.timestamp) ||
          a.event.service.localeCompare(b.event.service) ||
          a.event.source.localeCompare(b.event.source) ||
          a.event.line - b.event.line,
      );
      setRecords(rows);
      const { incidentPdf } = await import("./incidentPdf");
      const bytes = await incidentPdf(
        room,
        v,
        saved.turns,
        rows.map((r) => r.event),
      );
      if (signal.aborted) return;
      link = URL.createObjectURL(
        new Blob([bytes], { type: "application/pdf" }),
      );
      setUrl(link);
      const viewer = await import("pdfjs-dist");
      viewer.GlobalWorkerOptions.workerSrc = "/pdf.worker.js";
      const pdf = await viewer.getDocument({
        data: bytes,
        useSystemFonts: true,
        isEvalSupported: false,
        useWasm: false,
      }).promise;
      if (signal.aborted) {
        void pdf.destroy();
        return;
      }
      doc.current = pdf;
      setTotal(pdf.numPages);
    }
    load().catch((e) => {
      if (!signal.aborted)
        setMessage(
          link
            ? "Preview unavailable. Download the PDF to read it."
            : errorMessage(e),
        );
    });
    return () => {
      req.abort();
      if (link) URL.revokeObjectURL(link);
      void doc.current?.destroy();
    };
  }, [sid, room, version]);
  useEffect(() => {
    if (!total) return;
    let active = true;
    async function render() {
      const page = await doc.current!.getPage(number);
      const viewport = page.getViewport({ scale: 2 });
      const canvas = document.createElement("canvas");
      canvas.width = viewport.width;
      canvas.height = viewport.height;
      canvas.setAttribute("aria-label", "Report page " + number);
      await page.render({ viewport, canvas }).promise;
      if (active) {
        host.current!.replaceChildren(canvas);
        host.current!.scrollTo(0, 0);
        setMessage("");
      }
    }
    render().catch(() => {
      if (active)
        setMessage("Preview unavailable. Download the PDF to read it.");
    });
    return () => {
      active = false;
    };
  }, [total, number]);
  return (
    <Modal
      title="Incident report"
      close={close}
      action={
        <a
          className="pdfDownload"
          download={"PayLoom-" + room.id + "-" + sid + "-v" + selected + ".pdf"}
          aria-disabled={!url}
          href={url || undefined}
        >
          <Icon name="download" />
          Download PDF
        </a>
      }
    >
      <div className="paperWell">
        <div className="pdfToolbar">
          <span>
            {room.id} · Version {selected || "…"}
          </span>
          <div className="spacer" />
          <button
            className="icon"
            aria-pressed={zoom}
            aria-label={zoom ? "Fit page width" : "Zoom in"}
            onClick={() => toggle(!zoom)}
          >
            <Icon name={zoom ? "zoomOut" : "zoomIn"} />
          </button>
          <button
            className="icon"
            disabled={number === 1}
            aria-label="Previous page"
            onClick={() => setNumber(number - 1)}
          >
            <Icon name="back" />
          </button>
          <span id="pageNumber" aria-live="polite">
            {number} / {total || "…"}
          </span>
          <button
            className="icon"
            disabled={number >= total}
            aria-label="Next page"
            onClick={() => setNumber(number + 1)}
          >
            <Icon name="right" />
          </button>
        </div>
        {message && (
          <p id="pdfMessage" role="status">
            {message}
          </p>
        )}
        <div
          id="pdfPages"
          ref={host}
          className={zoom ? "zoomed" : ""}
          onClick={() => toggle(!zoom)}
        />
      </div>
      <aside className="reportSide">
        <h3>Saved versions</h3>
        {versions.map((v) => (
          <button
            className="entry"
            key={v.version}
            aria-current={selected === v.version}
            onClick={() => select(v.version)}
          >
            <Icon name={selected === v.version ? "check" : "file"} />
            <span>
              Version {v.version}
              <small>
                {v.created_at && new Date(v.created_at).toLocaleString()}
              </small>
            </span>
          </button>
        ))}
        <h4>Source lines</h4>
        <div className="refs">
          {records.map((c) => (
            <button
              key={c.event.event_id}
              className="cite"
              onClick={() => inspect(c)}
            >
              <Icon name="open" />
              {label(c.event)}
            </button>
          ))}
        </div>
      </aside>
    </Modal>
  );
}
