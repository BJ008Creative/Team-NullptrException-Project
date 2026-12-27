import { useId, useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { ArrowUpRight, CircleCheck, Construction, Droplets, Flag, Lamp, Leaf, MapPin, Navigation, Trash2 } from "lucide-react";
import { Button } from "./components/ui/button";
import { type Issue, type PublicIssue, type Status, categories, statusLabels, date } from "./api";

export const categoryIcons = {roads: Construction, drainage: Droplets, sanitation: Trash2, lighting: Lamp, parks: Leaf};

export function StatusTag({status}: {status: Status}) {
  return <span className={`status ${status}`}><i/>{statusLabels[status]}</span>;
}

export function CategoryIcon({category}: {category: string}) {
  const Icon = categoryIcons[category as keyof typeof categoryIcons] || Flag;
  return <span className={`category-icon ${category}`}><Icon size={18}/></span>;
}

export function Fault({message, onDismiss}: {message?: string; onDismiss?: () => void}) {
  const [dismissed, setDismissed] = useState(false);
  useEffect(() => setDismissed(false), [message]);
  return message && !dismissed ? <div className="fault" role="alert">
    <span>{message}</span>
    <button type="button" aria-label="Dismiss warning" onClick={() => {
      setDismissed(true);
      onDismiss?.();
    }}>&#215;</button>
  </div> : null;
}

export function ComplaintEditForm({description, location, lockLocation = false, onSave, onCancel}: {
  description: string; location: string; lockLocation?: boolean;
  onSave: (description: string, location: string) => Promise<void>; onCancel: () => void;
}) {
  const [draftDescription, setDescription] = useState(description);
  const [draftLocation, setLocation] = useState(location);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const changed = draftDescription.trim() !== description || draftLocation.trim() !== location;
  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try { await onSave(draftDescription.trim(), draftLocation.trim()); }
    catch (failure) { setError(failure instanceof Error ? failure.message : "Unable to save your changes."); }
    finally { setBusy(false); }
  }
  return <form className="form action-form" onSubmit={submit}>
    <label>Description<textarea rows={4} maxLength={4000} required value={draftDescription}
      onChange={event => setDescription(event.target.value)}/></label>
    <label>Street or landmark<input maxLength={250} required value={draftLocation} readOnly={lockLocation}
      onChange={event => setLocation(event.target.value)}/></label>
    {lockLocation && <p>Use Update public map pin to move a published location.</p>}
    <Fault message={error} onDismiss={() => setError("")}/>
    <div className="button-line">
      <Button type="submit" disabled={busy || !changed || !draftDescription.trim() || !draftLocation.trim()}>{busy ? "Saving…" : "Save changes"}</Button>
      <Button variant="outline" type="button" onClick={onCancel} disabled={busy}>Cancel</Button>
    </div>
  </form>;
}

export function Empty({title, text}: {title: string; text: string}) {
  return <div className="empty"><CircleCheck size={25}/><strong>{title}</strong><p>{text}</p></div>;
}

export function IssueRows({issues, admin, onOpen}: {issues: Issue[]; admin?: boolean; onOpen: (id: string) => void}) {
  if (!issues.length) return <Empty title="No complaints here" text={admin ? "New reports assigned to your department appear here. Try clearing any filters." : "Start a report in the assistant, or clear your filters to find an existing complaint."}/>;
  return <div className="issue-rows">{issues.map(issue => <button className="issue-row" key={issue.id} onClick={() => onOpen(issue.id)}>
    <CategoryIcon category={issue.category}/>
    <span className="issue-name"><strong>{issue.title}</strong><small>{issue.id} <span>·</span> {issue.location}</small></span>
    {admin && <span className={`priority ${issue.priority >= 65 ? "high" : ""}`}><Flag size={13}/>{issue.priority}</span>}
    <StatusTag status={issue.status}/>
    <time>{date(issue.updated_at)}</time><ArrowUpRight size={16} className="row-arrow"/>
  </button>)}</div>;
}

export function Dialog({title, children, onClose}: {title: string; children: ReactNode; onClose: () => void}) {
  const titleId = useId();
  const element = useRef<HTMLDialogElement>(null);
  useEffect(() => { element.current?.showModal(); }, []);
  return <dialog aria-labelledby={titleId} ref={element} className="dialog" onCancel={event => { event.preventDefault(); onClose(); }}
    onClick={event => { if (event.target === event.currentTarget) onClose(); }}>
    <div className="dialog-head"><h2 id={titleId}>{title}</h2><Button onClick={onClose} variant="ghost" aria-label="Close dialog">✕</Button></div>
    <div className="dialog-body">{children}</div>
  </dialog>;
}

const palette = ["#11c580", "#2a9c9a", "#ec8b54", "#e0af42", "#4d9971"];
const mapWidth = 670, mapHeight = 330;

function drawMap(canvas: HTMLCanvasElement) {
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.setTransform(2, 0, 0, 2, 0, 0);
  ctx.fillStyle = "#edf0ec";
  ctx.fillRect(0, 0, mapWidth, mapHeight);
  ctx.fillStyle = "#dcebdc";
  for (const [x, y, w, h] of [[25, 24, 130, 70], [385, 30, 115, 53], [85, 225, 92, 65], [475, 198, 154, 76]]) {
    ctx.beginPath();
    ctx.roundRect(x, y, w, h, 14);
    ctx.fill();
  }
  ctx.strokeStyle = "#d5e8ee";
  ctx.lineWidth = 32;
  ctx.beginPath();
  ctx.moveTo(570, -25);
  ctx.bezierCurveTo(490, 75, 634, 120, 575, 190);
  ctx.bezierCurveTo(510, 270, 620, 290, 625, 360);
  ctx.stroke();
  ctx.save();
  ctx.translate(310, 165);
  ctx.rotate(-.24);
  for (let i = -13; i <= 13; i++) {
    ctx.strokeStyle = "#fafbf9";
    ctx.lineWidth = i % 4 === 0 ? 8 : 3;
    ctx.beginPath();
    ctx.moveTo(i * 31, -320);
    ctx.lineTo(i * 31, 320);
    ctx.stroke();
    ctx.beginPath();
    ctx.moveTo(-490, i * 26);
    ctx.lineTo(490, i * 26);
    ctx.stroke();
  }
  ctx.restore();
}

export function IssueMap({issues, compact = false, focus}: {issues: PublicIssue[]; compact?: boolean; focus?: string}) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const [selected, setSelected] = useState<PublicIssue | null>(null);
  useEffect(() => { if (canvas.current) drawMap(canvas.current); }, []);
  useEffect(() => {
    if (focus) setSelected(issues.find(row => row.id === focus) || null);
  }, [issues, focus]);
  const shown = issues.slice(0, 100);
  const latitudes = shown.map(issue => issue.lat);
  const longitudes = shown.map(issue => issue.lng);
  const maxLat = Math.max(...latitudes);
  const minLng = Math.min(...longitudes);
  const latSpan = Math.max(.01, maxLat - Math.min(...latitudes));
  const lngSpan = Math.max(.01, Math.max(...longitudes) - minLng);
  const groups = new Map<string, PublicIssue[]>();
  for (const issue of shown) {
    const key = [issue.lat, issue.lng].join(',');
    groups.set(key, [...(groups.get(key) || []), issue]);
  }
  const pinGroups = [...groups.values()];
  const [group, setGroup] = useState<PublicIssue[]>([]);
  return <div className={`map ${compact ? "compact" : ""}`} aria-label="Approximate public complaint locations">
    <canvas width={mapWidth * 2} height={mapHeight * 2} ref={canvas} aria-hidden="true"/>
    {pinGroups.map(items => {const issue = items[0]; return <button key={issue.id} className="map-pin" style={{
      top: (latitudes.every(lat => lat === issue.lat) ? 50 : 14 + (maxLat - issue.lat) / latSpan * 66) + "%",
      left: (longitudes.every(lng => lng === issue.lng) ? 50 : 12 + (issue.lng - minLng) / lngSpan * 76) + "%",
      background: palette[Object.keys(categories).indexOf(issue.category)] || palette[0],
    }} aria-label={`${categories[issue.category]} ${issue.id}`} onClick={() => {setSelected(issue); setGroup(items);}}>{items.length > 1 ? items.length : <MapPin size={15}/>}</button>;})}
    <span className="map-label"><Navigation size={11}/> Schematic · approximate locations</span>
    {selected && <div className="map-popup"><strong>{categories[selected.category]}</strong><small>{selected.id} · {statusLabels[selected.status]}</small>
      {group.length > 1 && <select aria-label="Issues in this approximate area" value={selected.id} onChange={event => setSelected(group.find(item => item.id === event.target.value) || selected)}>
        {group.map(item => <option key={item.id} value={item.id}>{categories[item.category]} · {item.id}</option>)}</select>}
      <button aria-label="Close map marker" onClick={() => setSelected(null)}>×</button></div>}
  </div>;
}

export function Metric({label, value, detail, tone, icon}: {label: string; value: number; detail?: string; tone: string; icon: ReactNode}) {
  return <article className="metric"><div className={`metric-icon ${tone}`}>{icon}</div><p>{label}</p><strong>{value}</strong>{detail && <small>{detail}</small>}</article>;
}

export function SectionHead({title, children}: {title: string; children?: ReactNode}) {
  return <div className="section-heading"><h2>{title}</h2>{children}</div>;
}

export function QueryState({query}: {query: {isPending: boolean; error: unknown; refetch: () => unknown}}) {
  if (query.isPending) return <div className="query-skeleton" role="status"><span className="sr-only">Loading…</span><i/><i/><i/></div>;
  const reason = query.error instanceof Error ? query.error.message : String(query.error);
  if (query.error) return <div className="panel-body query-error" role="alert">
    <span>{reason === "Failed to fetch" ? "Couldn’t load updates. Check your connection." : reason}</span>
    <Button type="button" variant="outline" onClick={() => query.refetch()}>Retry</Button></div>;
  return null;
}

export function Pager({page, total, change}: {page: number; total: number; change: (n: number) => void}) {
  const pages = Math.max(1, Math.ceil(total / 25));
  if (pages === 1 && page === 1) return null;
  return <div className="pager">
    <Button variant="outline" disabled={page <= 1} onClick={() => change(page - 1)}>Previous</Button>
    <span>Page {page} of {pages}</span>
    <Button variant="outline" disabled={page >= pages} onClick={() => change(page + 1)}>Next</Button>
  </div>;
}
