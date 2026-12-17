import { useEffect, useState, type ReactNode } from "react";
import { caseNavigation, type Inbox, type ProactiveNavigation } from "./ProactiveInbox";
import { api, errorMessage } from "./sessionNavigation";

export type GraphWorkspace = {
  caseId: string;
  navigation: ProactiveNavigation;
  reload: () => void;
};

export function ProactiveGraphEntry({ investigationId, caseId, children }: {
  investigationId: string | null;
  caseId: string | null;
  children: (workspace: GraphWorkspace) => ReactNode;
}) {
  const [workspace, setWorkspace] = useState<Omit<GraphWorkspace, "reload">>();
  const [revision, setRevision] = useState(0);
  const [error, setError] = useState("");
  const reload = () => setRevision(value => value + 1);
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    async function read() {
      if (!investigationId || !/^[a-zA-Z0-9_-]+$/.test(investigationId) ||
          (caseId !== null && !/^[a-zA-Z0-9_-]+$/.test(caseId))) {
        throw new Error("This investigation link is incomplete.");
      }
      const result = await api<Inbox>("proactive?limit=1", { signal });
      if (!result.available) throw new Error("The proactive feed is unavailable.");
      let source = result.cases.find(item => caseId ? item.id === caseId : item.investigation_id === investigationId);
      let cases = result.cases;
      if (caseId && !source) {
        const archive = await api<Inbox>("proactive?case_id=" + encodeURIComponent(caseId), { signal });
        source = archive.available ? archive.cases.find(item => item.id === caseId) : undefined;
        if (source) cases = [...cases, source];
      }
      if (!source || source.investigation_id !== investigationId) {
        throw new Error("This investigation is unavailable in the selected proactive feed.");
      }
      if (!signal.aborted) {
        setWorkspace({ caseId: source.id, navigation: caseNavigation({ available: true, cases }) });
        setError("");
      }
    }
    void read().catch(e => {
      if (!signal.aborted) { setWorkspace(undefined); setError(errorMessage(e)); }
    });
    return () => controller.abort();
  }, [investigationId, caseId, revision]);
  if (workspace) return <>{children({ ...workspace, reload })}</>;
  return <main className="graphReturn">
    {error ? <div role="alert">{error} <button type="button" onClick={reload}>Retry</button></div> :
      <p role="status">Opening investigation…</p>}
    <a href="./#/proactive">Back to Proactive Warroom</a>
  </main>;
}
