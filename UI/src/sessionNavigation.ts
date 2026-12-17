export type SessionView = "chat" | "report";
export type Route = {
  view: SessionView | "rooms" | "agents" | "proactive";
  caseId?: string;
  tab?: "runs" | "chats" | "review" | "reports";
  sid: string;
  version?: number;
};
export const roomId = "INC-001";
const rooms: Route = { view: "rooms", sid: "" };
export function readRoute(): Route {
  const hash = location.hash;
  const proactive = /^#\/proactive(?:\/([a-zA-Z0-9_-]+))?\/?$/.exec(hash.split("?")[0]);
  if (proactive) {
    const value = new URLSearchParams(hash.split("?")[1]).get("tab");
    const tab = value === "chats" || value === "review" || value === "reports" ? value : "runs";
    return { view: "proactive", sid: "", caseId: proactive[1], tab };
  }
  if (hash === "#agents") return { view: "agents", sid: "" };
  const parts = hash.slice(1).split("/");
  if (
    parts[0] !== "" ||
    parts[1] !== "rooms" ||
    parts[2] !== roomId ||
    parts[3] !== "sessions" ||
    !/^[a-f0-9-]{36}$/i.test(parts[4] || "")
  )
    return rooms;
  if (parts.length === 5 || (parts.length === 6 && parts[5] === "conversation"))
    return { view: "chat", sid: parts[4] };
  if (
    parts[5] === "report" &&
    (parts.length === 6 ||
      (parts.length === 7 && /^[1-9]\d{0,8}$/.test(parts[6])))
  )
    return {
      view: "report",
      sid: parts[4],
      version: parts[6] ? Number(parts[6]) : undefined,
    };
  return rooms;
}
export function sessionPath(sid: string, view: SessionView, version?: number) {
  return `/rooms/${roomId}/sessions/${sid}/${view === "chat" ? "conversation" : "report"}${version ? "/" + version : ""}`;
}
export function investigationPath(investigation: string, caseId: string, tab: NonNullable<Route["tab"]>, turnId?: string, report = false) {
  const params = new URLSearchParams({ investigation, from: "proactive", case: caseId, tab });
  if (turnId) params.set("turn_id", turnId);
  if (report) params.set("view", "report");
  return "./v1.html?" + params;
}
export class HttpError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}
export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch("/api/v1/" + path, init);
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    throw new HttpError(
      response.status,
      payload.detail || "Could not load the investigation.",
    );
  }
  return response.json();
}
export const errorMessage = (error: unknown) =>
  error instanceof Error ? error.message : "Request failed.";
export type Room = {
  id: string;
  title: string;
  summary: string;
  services: string[];
  window_label: string;
  dataset_label: string;
};
export type Profile = {
  id: string;
  label: string;
  available: boolean;
  detail: string;
};
