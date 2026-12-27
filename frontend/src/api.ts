export type Account = {name: string; email: string; role: "citizen" | "admin"; developer: boolean; demo: boolean; departments: string[]; languages?: string[]};
export type Status = "NotResolved" | "WorkInProgress" | "AdminVerified" | "Completed";
export type Issue = {
  id: string; title: string; description: string; category: string; location: string; department: string;
  status: Status; priority: number; verification_state: string; reporters: number; updated_at: string;
  created_at: string; sla_flag: boolean; resolution: string | null; lat: number | null; lng: number | null;
  priority_reasons: {label: string; points: number}[];
};
export type Media = {id: string; name: string; mime: string};
export type Pin = {lat: number; lng: number};
export type Detail = Issue & {can_edit: boolean;unchecked_repair?: number; can_publish_pin: boolean; map_public: boolean;evidence: {id: string; media_id: string; kind: string; name: string; mime: string}[];
  timeline: {status: Status; previous: Status | null; reason: string; at: string}[]};
export type PublicIssue = Pick<Issue, "id" | "category" | "status"> & {lat: number; lng: number};
export type Page<T> = {items: T[]; total: number};
export type ProviderInfo = {audio_mb: number; routes: Record<string, {provider: string; model: string}[]>};
export type Notice = {target: "verification" | "map" | "complaint"; invitation?: string;id: string; message: string; read: boolean; at: string; complaint_id: string; delivery: string};
export type Invitation = {department: string; photos: string[]; repair_at: string | null;id: string; complaint_id: string; category: string; state: string; expires_at: string;
  lat: number | null; lng: number | null};
export type Place = {label: string; lat: number | null; lng: number | null};
export type Preview = {id: string; description: string; location: string; department: string; urgency: string; evidence_count: number; has_coordinates?: boolean};
export type Message = {restart?: boolean;role: "user" | "assistant"; text: string; at: string; preview?: Preview; submitted?: string;
  action?: {label: string; verify?: string; issue?: string; edit?: boolean};
  needs?: string; items?: (Pick<Issue,"id"|"title"|"status"|"department"> & {priority?: number})[];
  sources?: {document: string; section: string; text: string}[]; media_ids?: string[]};

export async function api<T>(path: string, options: RequestInit = {}): Promise<T> {
  const headers = new Headers(options.headers);
  if (options.body && !(options.body instanceof FormData)) headers.set("Content-Type", "application/json");
  const response = await fetch("/api" + path, {...options, headers, credentials: "same-origin"});
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(typeof error.detail === "string" ? error.detail :
      Array.isArray(error.detail) ? error.detail.map((item: {msg: string}) => item.msg).join(" ") : response.status >= 500 ? "JanSetu couldn’t reach the service. Please try again in a moment." : "Please check your message and try again.");
  }
  return response.json() as Promise<T>;
}

export function send<T>(path: string, data: unknown, method = "POST", idempotency?: string) {
  return api<T>(path, {method, body: JSON.stringify(data),
    headers: idempotency ? {"Idempotency-Key": idempotency} : undefined});
}

export async function upload(file: File) {
  const body = new FormData();
  body.append("file", file);
  return api<Media>("/media", {method: "POST", body});
}

export const statusLabels: Record<Status, string> = {
  NotResolved: "Not resolved", WorkInProgress: "In progress", AdminVerified: "Awaiting verification", Completed: "Completed",
};

export const categories: Record<string, string> = {
  roads: "Roads & infrastructure", sanitation: "Sanitation", drainage: "Water & drainage", lighting: "Street lighting", parks: "Parks & green spaces",
};

export function date(value: string) {
  const normalized = /(?:Z|[+-]\d\d:\d\d)$/.test(value) ? value : value + "Z";
  const timestamp = new Date(normalized);
  const minutes = Math.round((timestamp.getTime() - Date.now()) / 60000);
  if (Math.abs(minutes) < 1) return "Just now";
  if (Math.abs(minutes) < 60) return new Intl.RelativeTimeFormat(undefined, {numeric: "auto"}).format(minutes, "minute");
  if (Math.abs(minutes) < 1440) return new Intl.RelativeTimeFormat(undefined, {numeric: "auto"}).format(Math.round(minutes / 60), "hour");
  return timestamp.toLocaleDateString(undefined, {month: "short", day: "numeric"});
}

export function err(error: unknown) {
  return error instanceof Error ? error.message : "The request failed.";
}
