import { lazy, Suspense } from "react";
import { useRef, useState } from "react";
import { Link } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Camera, CircleCheck, Clock3, Flag, MapPin, ShieldCheck, UsersRound } from "lucide-react";
import { api, categories, date, err, send, statusLabels, upload, type Detail, type Invitation, type Media, type Pin } from "./api";
import { Button } from "./components/ui/button";
import { CategoryIcon, ComplaintEditForm, Dialog, Fault, StatusTag } from "./ui";
const PinMap = lazy(() => import("./issue-map"));

type RepairCheck = {passed: boolean; manual?: boolean; message: string; media: Media};
type Comparison = {comparison: string; observations: string[]; limitations: string[]};
type Action = "start" | "resolve" | "confirm" | "dispute" | "community" | "evidence" | "escalate";
const actions: Record<Action, string> = {
  start: "Start work", resolve: "Add repair evidence", confirm: "Confirm resolution", dispute: "Dispute resolution",
  community: "Request community verification", evidence: "Add evidence", escalate: "Escalate",
};

function EvidenceComparison({before, after}: {before: string; after: string}) {
  const [position, setPosition] = useState(50);
  return <figure className="repair-comparison">
    <div className="repair-photos">
      <img src={after} alt="After repair"/>
      <img src={before} alt="Before repair" style={{clipPath: `inset(0 ${100 - position}% 0 0)`}}/>
      <div className="comparison-divider" style={{left: `${position}%`}}/>
    </div>
    <label>Compare before and after
      <input type="range" min={0} max={100} value={position} onChange={event => setPosition(Number(event.target.value))}/>
    </label>
    <figcaption><span>Before repair</span><span>After repair</span></figcaption>
  </figure>;
}

function EvidenceInput({files, setFiles, required = false}: {files: File[]; setFiles: (files: File[]) => void; required?: boolean}) {
  const [overflow, setOverflow] = useState("");
  return <><label className="evidence-input"><Camera size={21}/><span>{files.length ? `${files.length} ${files.length === 1 ? "photo" : "photos"} selected` :
    required ? "Choose an evidence photo" : "Attach evidence photos (optional)"}</span>
    <small>Up to 8 photos</small><input type="file" accept="image/jpeg,image/png,image/webp" multiple required={required}
      onChange={e => {
        const chosen = Array.from(e.target.files || []);
        setOverflow(chosen.length > 8 ? "Not included: " + chosen.slice(8).map(file => file.name).join(", ") : "");
        setFiles(chosen.slice(0, 8));
      }}/></label><Fault message={overflow} onDismiss={() => setOverflow("")}/></>;
}

export function IssueDetail({id, admin, onClose, readOnly = false, chatThread, openEditor = false}: {
  id: string; admin: boolean; onClose: () => void; readOnly?: boolean; chatThread?: string; openEditor?: boolean;
}) {
  const [editing, setEditing] = useState(openEditor);
  const client = useQueryClient();
  const issue = useQuery({queryKey: ["issue", id], queryFn: () => api<Detail>(`/complaints/${id}`)});
  const [action, setAction] = useState<Action>();
  const [note, setNote] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [placingPin, setPlacingPin] = useState(false);
  const [pin, setPin] = useState<Pin>();
  async function publishPin() {
    if (!pin) return;
    setBusy(true); setError("");
    try {
      await send(`/complaints/${id}/public-pin`, pin, "PUT");
      setPlacingPin(false);
      await client.invalidateQueries();
    } catch (failure) {setError(err(failure));}
    finally {setBusy(false);}
  }
  const [comparison, setComparison] = useState<Comparison>();
  const operation = useRef<{id: string; fingerprint: string; media: Media[]} | undefined>(undefined);
  const [checks, setChecks] = useState<RepairCheck[]>([]);
  const [checking, setChecking] = useState(false);
  const [reviewed, setReviewed] = useState(false);
  const generation = useRef(0);
  const manual = checks.some(check => check.manual);
  const ready = !checking && !!files.length && checks.length === files.length &&
    checks.every(check => check.passed || (check.manual && reviewed));
  async function checkPhotos(selected: File[], reuse: RepairCheck[] = []) {
    const run = ++generation.current;
    setFiles(selected); setChecks([]); setReviewed(false); setError(""); setChecking(true);
    operation.current = undefined;
    try {
      for (const [index, file] of selected.entries()) {
        const media = reuse[index]?.media ?? await upload(file);
        if (generation.current !== run) return;
        const result = await send<Omit<RepairCheck, "media">>(`/complaints/${id}/repair-check/${media.id}`, {});
        if (generation.current !== run) return;
        setChecks(previous => [...previous, {...result, media}]);
      }
    } catch (failure) {
      if (generation.current === run) setError(err(failure));
    } finally {
      if (generation.current === run) setChecking(false);
    }
  }
  function resetCheck() {
    generation.current++;
    setChecking(false); setChecks([]); setReviewed(false);
  }
  const row = issue.data;
  const available: Action[] = row ? admin ?
    row.status === "NotResolved" ? ["start", "resolve", "escalate"] : row.status === "WorkInProgress" ? ["resolve", "escalate"] : [] :
    row.status === "AdminVerified" ? ["confirm", "dispute", ...(row.verification_state === "awaiting_community" ? [] : ["community"] as const), "evidence"] : ["evidence"] : [];
  function choose(next: Action) {
    resetCheck(); setAction(next); setNote(""); setFiles([]); setError(""); operation.current = undefined;
  }
  async function apply() {
    if (!action || busy || (action === "resolve" && !ready)) return;
    setError(""); setBusy(true);
    try {
      const fingerprint = JSON.stringify([action, note, files.map(x => [x.name, x.lastModified, x.size])]);
      if (operation.current?.fingerprint !== fingerprint) {
        const media = action === "resolve" ? checks.map(check => check.media) : await Promise.all(files.map(upload));
        operation.current = {id: crypto.randomUUID(), fingerprint, media};
      }
      const pending = operation.current;
      await send(`/complaints/${id}/actions`, {action, note, approved: true, media_ids: pending.media.map(x => x.id)}, "POST", pending.id);
      setAction(undefined); setNote(""); setFiles([]); operation.current = undefined;
      await client.invalidateQueries();
    } catch (error) {setError(err(error));}
    finally {setBusy(false);}
  }
  const before = row?.evidence.find(item => item.kind === "original" && item.mime.startsWith("image/"));
  const after = row?.evidence.findLast(item => item.kind === "resolution" && item.mime.startsWith("image/"));
  return <Dialog title={row?.id || "Complaint details"} onClose={onClose}>
    {issue.isPending && <p className="loading">Loading complaint…</p>}
    {issue.isError && <Fault message={err(issue.error)}/>}
    {row && <>
      <div className="detail-title"><CategoryIcon category={row.category}/><div><h3>{row.title}</h3><p>{row.department}</p></div></div>
      <div className="detail-meta"><StatusTag status={row.status}/><span><MapPin size={15}/>{row.location}</span>
        <span><UsersRound size={15}/>{row.reporters} {row.reporters === 1 ? "reporter" : "reporters"}</span>
        {admin && <span><Flag size={15}/>Priority {row.priority}</span>}</div>
      <p className="description">{row.description}</p>
      {chatThread && row.can_edit && (editing ?
        <ComplaintEditForm description={row.description} location={row.location} lockLocation={row.map_public}
          onCancel={() => setEditing(false)} onSave={async (description, location) => {
            await send(`/chat/complaints/${id}?thread=${encodeURIComponent(chatThread)}`,
              {description, location, expected_updated_at: row.updated_at}, "PUT");
            await client.invalidateQueries();
            onClose();
          }}/> :
        <Button type="button" variant="outline" disabled={busy} onClick={() => setEditing(true)}>Edit complaint</Button>)}
      {chatThread && editing && !row.can_edit && <p>This complaint can only be edited before work starts and before other reports are linked.</p>}
      {row.can_publish_pin && <Button variant="outline" onClick={() => setPlacingPin(value => !value)}>
        {placingPin ? "Close pin picker" : row.map_public && row.lat !== null ? "Update public map pin" : "Add public map pin"}
      </Button>}
      {placingPin && <><Suspense fallback={<p>Loading map…</p>}><PinMap issues={[]} compact
        selectedPin={pin} onPick={setPin}/></Suspense>
        <p>This publishes the approximate issue location on the public map.</p>
        <Button disabled={!pin || busy} onClick={publishPin}>Publish pin</Button></>}
      {admin && <section className="priority-breakdown">
        <h3>Priority breakdown</h3>
        {row.sla_flag && <p>Response target exceeded</p>}
        <dl>{row.priority_reasons.map(item => <div key={item.label}><dt>{item.label}</dt><dd>+{item.points}</dd></div>)}</dl>
      </section>}
      {row.resolution && <div className="resolution"><h3><ShieldCheck size={19}/>Department repair summary</h3><p>{row.resolution}</p></div>}
      {before && after && <EvidenceComparison before={`/api/media/${before.media_id}`} after={`/api/media/${after.media_id}`}/>}
      {!!row.evidence.length && <section aria-label="Evidence">
        <h3>Evidence</h3>
        <div className="evidence-grid">{row.evidence.map(item => {
          const label = item.kind === "original" ? "Before repair" : item.kind === "resolution" ? "After repair" : item.kind === "confirmation" ? "Resident confirmation photo" : "Additional evidence";
          const url = `/api/media/${item.media_id}`;
          return <figure key={item.id}>{item.mime.startsWith("image/") ?
            <a href={url} target="_blank" rel="noreferrer" aria-label={`Open ${label.toLowerCase()} photo at full size`}><img src={url} alt={label}/></a> :
            <audio controls src={url}/>}<figcaption>{label}</figcaption></figure>;
        })}</div>
      </section>}
      {admin && row.unchecked_repair && <div className="notice-box">
        <strong>Repair photos were submitted without a passing photo check.</strong>
        <p>If the photos do not match, reopen the complaint for new evidence. This will notify the reporter.</p>
        <Button type="button" disabled={busy} onClick={async () => {
          setBusy(true); setError("");
          try {
            await send(`/complaints/${id}/return-repair/${row.unchecked_repair}`, {});
            setComparison(undefined);
            await client.invalidateQueries();
          } catch (failure) {setError(err(failure));} finally {setBusy(false);}
        }}>Reopen for new evidence</Button>
      </div>}
      {row.resolution && <Button variant="outline" disabled={busy} onClick={async () => {
        setBusy(true); setError("");
        try {setComparison(await api<Comparison>(`/complaints/${id}/comparison`));}
        catch (error) {setError(err(error));} finally {setBusy(false);}
      }}>{busy ? "Checking evidence…" : "Analyse repair photos"}</Button>}
      {comparison && <div className="notice-box"><strong>{comparison.comparison.replaceAll("_", " ")}</strong>
        <p>{[...comparison.observations, ...comparison.limitations].join(" ")}</p></div>}
      <h3 className="timeline-heading">Complaint timeline</h3>
      <ol className="timeline">{row.timeline.map((entry, index) =>
        <li key={index}><span className="timeline-point"/><div><strong>{entry.reason}</strong>
          <small><Clock3 size={13}/>{date(entry.at)} · {statusLabels[entry.status]}</small></div></li>)}</ol>
      {readOnly && <Button asChild><Link to={`/citizen/chat?issue=${id}`}>Manage in chat</Link></Button>}
      {!readOnly && !action && !!available.length && <div className="button-line">{available.map(x =>
        <Button key={x} variant={x === "confirm" || x === "resolve" || x === "start" ? "default" : "outline"} disabled={busy} onClick={() => choose(x)}>{actions[x]}</Button>)}</div>}
      {!readOnly && action && <form className="form action-form" onSubmit={e => {e.preventDefault(); void apply();}}>
        <h3>{actions[action]}</h3>
        {["resolve", "dispute", "escalate", "evidence"].includes(action) && <label>{action === "resolve" ? "Repair summary" : action === "evidence" ? "Notes (optional)" : "Reason"}
          <textarea required={action !== "evidence"} value={note} maxLength={4000} onChange={e => setNote(e.target.value)}/></label>}
        {["resolve", "dispute", "evidence"].includes(action) && <fieldset disabled={busy}>
          <EvidenceInput files={files} setFiles={action === "resolve" ? checkPhotos : setFiles} required={action !== "dispute"}/>
        </fieldset>}
        {action === "resolve" && <div className="repair-review" aria-live="polite">
          {checks.map(check => <div className="notice-box" key={check.media.id}>
            <img src={`/api/media/${check.media.id}`} alt="After repair"/>
            <div><strong>{check.manual ? "Manual review needed" : check.passed ? "Repair appears complete" : "Repair could not be verified"}</strong>
            <p>{check.message}</p></div>
          </div>)}
          {checking && <p>Checking photo {Math.min(checks.length + 1, files.length)} of {files.length} against the original...</p>}
          {!checking && !!files.length && (checks.length !== files.length || checks.some(c => !c.passed && !c.manual)) &&
            <Button type="button" variant="outline" onClick={() => checkPhotos(files, checks)}>Retry photo check</Button>}
          {manual && <label className="check"><input type="checkbox" checked={reviewed} onChange={e => setReviewed(e.target.checked)}/>I reviewed the repair photos and confirm the work is complete.</label>}
        </div>}
        {action === "community" && <p>Invite nearby opted-in citizens to verify this issue using an approximate location.</p>}
        <div className="button-line"><Button type="submit" disabled={busy || (action === "resolve" && (!ready || !note.trim()))}>{busy ? "Saving…" : action === "resolve" ? "Submit" : actions[action]}</Button>
          <Button variant="ghost" type="button" disabled={busy} onClick={() => {resetCheck(); setAction(undefined);}}>Cancel</Button></div>
      </form>}
      <Fault message={error}/>
    </>}
  </Dialog>;
}

export function VerificationForm({invitation, onClose}: {invitation: Invitation; onClose: () => void}) {
  const client = useQueryClient();
  const [outcome, setOutcome] = useState("");
  const [receipt, setReceipt] = useState("");
  const [feedback, setFeedback] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const saved = useRef<{signature: string; id: string; media: Media[]} | undefined>(undefined);
  async function submit() {
    if (!outcome || busy) return;
    setBusy(true); setError("");
    try {
      const signature = JSON.stringify([outcome, feedback, files.map(file => [file.name, file.lastModified, file.size])]);
      if (saved.current?.signature !== signature) {
        saved.current = {signature, id: crypto.randomUUID(), media: await Promise.all(files.map(upload))};
      }
      const result = await send<{status: Detail["status"]}>(`/verification/${invitation.id}`, {outcome, feedback, approved: true, media_ids: saved.current.media.map(x => x.id)}, "POST", saved.current.id);
      setReceipt(statusLabels[result.status]);
      await client.invalidateQueries();
    } catch (error) {setError(err(error));}
    finally {setBusy(false);}
  }
  return <Dialog title="Community verification" onClose={onClose}>
    <div className="detail-title"><CategoryIcon category={invitation.category}/><div><h3>{categories[invitation.category]}</h3>
      <p>{invitation.complaint_id} · Approx. {invitation.lat ?? "—"}, {invitation.lng ?? "—"}</p></div></div>
    <p>{invitation.department}{invitation.repair_at && " reported a repair on " + date(invitation.repair_at)}</p>
    {receipt ? <div className="notice-box" role="status">Observation saved. Complaint status: {receipt}. <Button onClick={onClose}>Done</Button></div> :
    invitation.state !== "pending" ? <p className="notice-box"><CircleCheck size={17}/> Invitation {invitation.state}.</p> :
      <form className="form" onSubmit={e => {e.preventDefault(); void submit();}}>
        <p>Inspect the location and describe what you can see. This invitation expires {date(invitation.expires_at)}.</p>
        <div className="evidence-grid">{invitation.photos?.map(id =>
          <a key={id} href={`/api/media/${id}`} target="_blank" rel="noreferrer"><img src={`/api/media/${id}`} alt="Department repair photo"/></a>)}</div>
        <label>Observation<select required disabled={busy} value={outcome} onChange={e => setOutcome(e.target.value)}>
          <option value="">Choose what you observed</option><option value="fixed">The issue appears fixed</option><option value="unresolved">The issue remains</option></select></label>
        {outcome && <p className="notice-box" role="status">{outcome === "fixed" ? "Submitting will close this complaint as completed." : "Submitting will reopen this complaint."}</p>}
        <label>Field notes<textarea required value={feedback} maxLength={4000} onChange={e => setFeedback(e.target.value)}/></label>
        <EvidenceInput files={files} setFiles={setFiles} required/>
        <Fault message={error} onDismiss={() => setError("")}/><Button disabled={busy || !outcome}>{busy ? "Submitting…" : "Submit observation"}</Button>
      </form>}
  </Dialog>;
}
