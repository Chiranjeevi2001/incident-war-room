import { useState } from "react";
import { Icon } from "./Visuals";
import { api, errorMessage } from "./sessionNavigation";

type Item = { id: string; title: string; risk: "low" | "medium" | "high" };
export type Proposal = Item & { service: string; reason: string; options: Item[] };
export type Review = { action: "approve" | "reject" | "swap"; turn_id: string; runbook_id: string };
export type ReviewProps = {
  sid: string;
  decision?: Review;
  superseded: boolean;
  disabled: boolean;
  refresh: () => void;
};

export function RunbookReview({ proposal, tid, review }: {
  proposal: Proposal;
  tid: string;
  review: ReviewProps;
}) {
  const [choice, choose] = useState(proposal.id);
  const [confirmation, confirm] = useState("");
  const [busy, saving] = useState(false);
  const [error, setError] = useState("");
  const item = proposal.options.find(r => r.id === (review.decision?.runbook_id ?? choice)) ?? proposal;
  const high = item.risk === "high";
  const swap = item.id !== proposal.id;
  async function submit(action: Review["action"]) {
    saving(true);
    setError("");
    try {
      await api("sessions/" + review.sid + "/turns/" + tid + "/decision", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action, runbook_id: action === "reject" ? proposal.id : item.id, confirmation }),
      });
      review.refresh();
    } catch (e) {
      setError(errorMessage(e));
      saving(false);
    }
  }
  return (
    <section className="runbook" aria-label="Runbook review">
      <div className="subhead"><Icon name="book" />{review.decision ? "Runbook decision" : "Recommended runbook"}</div>
      <div className="bookTitle"><code>{item.id}</code><b>{item.title}</b></div>
      <div className={high ? "risk high" : "risk"}>
        {high && <Icon name="alert" />} {high ? "High risk" : item.risk === "medium" ? "Medium risk" : "Low risk"} · {proposal.service}
      </div>
      <p>{swap ? "Alternative to " + proposal.id + ". Verify prerequisites before acting." : proposal.reason}</p>
      {review.decision ? (
        <strong>{review.decision.action === "reject" ? "Rejected" : "Approved"} · No action was executed.</strong>
      ) : review.superseded ? <small>A newer investigation has replaced this recommendation.</small> : (
        <>
          {proposal.options.length > 1 && <label>Runbook
            <select value={choice} disabled={busy} onChange={e => { choose(e.target.value); confirm(""); }}>
              {proposal.options.map(r => <option key={r.id} value={r.id}>{r.id} · {r.title} ({r.risk} risk)</option>)}
            </select>
          </label>}
          {high && <label>Type {item.id} to approve this high-risk runbook
            <input autoComplete="off" value={confirmation} onChange={e => confirm(e.target.value)} />
          </label>}
          <small>This records your decision only. An engineer performs the steps.</small>
          <div className="replyActions">
            <button className="approve" disabled={busy || review.disabled || (high && confirmation !== item.id)}
              onClick={() => submit(swap ? "swap" : "approve")}>{swap ? "Approve alternative" : "Approve"}</button>
            <button className="plain" disabled={busy || review.disabled} onClick={() => submit("reject")}>Reject {proposal.id}</button>
          </div>
          {error && <p role="alert">{error}</p>}
        </>
      )}
    </section>
  );
}
