import { useEffect, useState } from "react";
import { Icon } from "./Visuals";
import { api } from "./sessionNavigation";
import { istExecutionDay, istLogDate, istTimestamp } from "./ingestionTime";
import "./proactiveOverview.css";

type Receipt = {
  day: string;
  status: "succeeded" | "failed" | "incomplete" | "missing" | "scheduled" | "unavailable";
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
  records: number | null;
  objects: number | null;
};
type UploadAttempt = Receipt & { id: string; started_at: string; scheduled: boolean };
type Page = { available: boolean; runs: UploadAttempt[]; next_cursor: string | null };

const labels: Record<Receipt["status"], string> = {
  succeeded: "Succeeded", failed: "Failed", incomplete: "Incomplete", missing: "No receipt",
  scheduled: "Scheduled", unavailable: "Unavailable",
};
const outcomeText: Partial<Record<Receipt["status"], string>> = {
  missing: "No receipt was found for today’s 09:00 IST upload.",
  incomplete: "The receipt records a start. A final outcome has not been recorded.",
  scheduled: "The scheduled upload time is still ahead.",
  unavailable: "The uploader receipts are unavailable.",
};
const count = new Intl.NumberFormat("en-GB");

function ReceiptStatus({ status }: { status: Receipt["status"] }) {
  return <span className={"receiptStatus " + status}>{labels[status]}</span>;
}

function ReceiptDetails({ receipt, showDay = false }: { receipt: Receipt; showDay?: boolean }) {
  return <>
    <dl className="receiptFields">
      {showDay && <div><dt>Log date</dt><dd>{istLogDate(receipt.day)}</dd></div>}
      {receipt.started_at && <div><dt>Started</dt><dd><time dateTime={receipt.started_at}>{istTimestamp(receipt.started_at)}</time></dd></div>}
      {receipt.finished_at && <div><dt>Finished</dt><dd><time dateTime={receipt.finished_at}>{istTimestamp(receipt.finished_at)}</time></dd></div>}
      {receipt.status === "succeeded" && receipt.objects != null &&
        <div><dt>Confirmed objects</dt><dd>{count.format(receipt.objects)}</dd></div>}
      {receipt.status === "succeeded" && receipt.records != null &&
        <div><dt>Log records</dt><dd>{count.format(receipt.records)}</dd></div>}
    </dl>
    {(receipt.error || outcomeText[receipt.status]) &&
      <p className="receiptMessage">{receipt.error || outcomeText[receipt.status]}</p>}
  </>;
}

function HistoryRows() {
  const [runs, setRuns] = useState<UploadAttempt[]>([]);
  const [cursor, setCursor] = useState("");
  const [next, setNext] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(false);
  const [available, setAvailable] = useState(true);
  const [attempt, retry] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true); setError(false);
    const query = cursor ? "?cursor=" + encodeURIComponent(cursor) : "";
    api<Page>("proactive/daily-upload/history" + query, { signal: controller.signal, cache: "no-store" })
      .then(page => {
        if (controller.signal.aborted) return;
        setAvailable(page.available);
        setRuns(previous => cursor ? [...previous, ...page.runs.filter(row => !previous.some(r => r.id === row.id))] : page.runs);
        setNext(page.next_cursor);
      }).catch(() => { if (!controller.signal.aborted) setError(true); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [cursor, attempt]);

  return <div className="receiptList">
    {runs.map(row => <details key={row.id} className="receiptRow">
      <summary>
        <Icon name="right" />
        <time dateTime={row.started_at}>{istTimestamp(row.started_at)}</time>
        <span className="receiptKind">{row.scheduled ? "09:00 schedule" :
          istExecutionDay(row.started_at) === istLogDate(row.day) ? "Additional upload" : "Backfill"}</span>
        <ReceiptStatus status={row.status} />
      </summary>
      <div className="receiptBody"><ReceiptDetails receipt={row} showDay /></div>
    </details>)}
    {error ? <p className="ovMeta" role="alert">Couldn’t read the upload history. <button type="button" className="receiptLink" onClick={() => retry(n => n + 1)}>Retry history</button></p> :
      loading ? <p className="ovMeta" role="status">Reading upload receipts…</p> :
      !available ? <p className="ovMeta">Upload history is unavailable.</p> :
      !runs.length ? <p className="ovMeta">No upload attempts recorded.</p> :
      next && <button className="receiptLink" type="button" onClick={() => setCursor(next)}>Show older uploads</button>}
  </div>;
}

export function DailyUploadHistory({ revision }: { revision: number }) {
  const [receipt, setReceipt] = useState<Receipt>();
  const [error, setError] = useState(false);
  const [showHistory, setShowHistory] = useState(false);
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    api<Receipt>("proactive/daily-upload", { signal: controller.signal, cache: "no-store" })
      .then(result => { if (!controller.signal.aborted) { setReceipt(result); setError(false); } })
      .catch(() => { if (!controller.signal.aborted) { setReceipt(undefined); setError(true); } });
    return () => controller.abort();
  }, [revision, refresh]);
  return <section className="dailyReceipt" aria-label="Daily upload">
    <header className="receiptHead"><div>
      <p className="ovKicker">OCI Object Storage · 09:00 IST daily</p>
      <h2>Daily upload</h2>
      {receipt && <p className="ovMeta">{istLogDate(receipt.day)}</p>}
    </div>{receipt && <ReceiptStatus status={receipt.status} />}</header>
    {receipt ? <ReceiptDetails receipt={receipt} /> :
      error ? <p className="ovMeta" role="alert">Couldn’t read the daily upload receipt.</p> :
      <p className="ovMeta" role="status">Reading today’s upload receipt…</p>}
    <section className="receiptHistory" aria-label="Upload history">
      <div className="receiptActions">
        <button type="button" className="receiptLink" aria-expanded={showHistory} onClick={() => setShowHistory(!showHistory)}>
          <Icon name="history" />{showHistory ? "Hide upload history" : "Show upload history"}
        </button>
        <button type="button" className="receiptLink" onClick={() => setRefresh(n => n + 1)}>
          <Icon name="retry" />Refresh receipts
        </button>
      </div>
      {showHistory && <HistoryRows key={refresh} />}
    </section>
  </section>;
}
