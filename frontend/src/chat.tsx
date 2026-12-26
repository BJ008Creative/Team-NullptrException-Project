import { useEffect, useRef, useState, type FormEvent } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router-dom";
import { ArrowDown, ArrowRight, ArrowUp, AudioLines, Check, FileImage, LocateFixed, MapPin, MessageSquareText,
  Mic, Paperclip, Plus, ShieldCheck, Sparkles, Square, X } from "lucide-react";
import { Button } from "./components/ui/button";
import { api, categories, err, send, upload, type Account, type Invitation, type Issue, type Media, type Message, type Place, type Preview } from "./api";
import { Dialog, Fault, IssueRows, SectionHead, StatusTag } from "./ui";
import { IssueDetail, VerificationForm } from "./issues";

const citizenPrompts = [
  {icon: MessageSquareText, text: "Report an issue", prompt: "I want to report an issue."},
  {icon: ArrowDown, text: "Track my complaints", prompt: "Show my complaints and their status."},
  {icon: ShieldCheck, text: "How verification works", prompt: "What are the rules for resolution verification?"},
];
const adminPrompts = [
  {icon: MessageSquareText, text: "Show priority queue", prompt: "Show the department priority queue."},
  {icon: MapPin, text: "Check nearby work", prompt: "Check whether other departments have ongoing work."},
  {icon: ShieldCheck, text: "Review response targets", prompt: "What are the priority and SLA rules?"},
];

function LocationPicker({value, onSave, onClose}: {value: Place | null; onSave: (place: Place) => void; onClose: () => void}) {
  const [label, setLabel] = useState(value?.label || "");
  const [lat, setLat] = useState(value?.lat?.toString() || "");
  const [lng, setLng] = useState(value?.lng?.toString() || "");
  const [error, setError] = useState("");
  const [finding, setFinding] = useState(false);
  function locate() {
    if (!navigator.geolocation) return setError("Location access is unavailable in this browser.");
    setFinding(true);
    navigator.geolocation.getCurrentPosition(position => {
      setLat(position.coords.latitude.toFixed(5));
      setLng(position.coords.longitude.toFixed(5));
      if (!label) setLabel("Shared map location");
      setFinding(false);
    }, failure => {setError(failure.message); setFinding(false);}, {timeout: 12000});
  }
  return <Dialog title="Share issue location" onClose={onClose}>
    <form className="form" onSubmit={e => {e.preventDefault(); if (Boolean(lat) !== Boolean(lng)) return setError("Enter both coordinates.");
      onSave({label: label.trim(), lat: lat ? +lat : null, lng: lng ? +lng : null});}}>
      <label>Street or landmark<input required maxLength={250} value={label} onChange={e => setLabel(e.target.value)} placeholder="e.g. Oak Avenue near the library"/></label>
      <Button type="button" variant="outline" onClick={locate} disabled={finding}><LocateFixed size={16}/>{finding ? "Finding location…" : "Use current location"}</Button>
      <div className="two-fields">
        <label>Latitude<input type="number" step="any" min="-90" max="90" value={lat} onChange={e => setLat(e.target.value)}/></label>
        <label>Longitude<input type="number" step="any" min="-180" max="180" value={lng} onChange={e => setLng(e.target.value)}/></label>
      </div>
      <Fault message={error}/><Button type="submit">Attach location</Button>
    </form>
  </Dialog>;
}

export function ChatPage({user}: {user: Account}) {
  const client = useQueryClient();
  const [params, setParams] = useSearchParams();
  const issue = params.get("issue");
  const invite = params.get("verify");
  const admin = user.role === "admin";
  const departmentQueue = useQuery({queryKey: ["issues"], queryFn: () => api<Issue[]>("/complaints"), enabled: admin});
  const history = useQuery({queryKey: ["chat"], queryFn: () => api<{messages: Message[]}>("/chat")});
  const invitations = useQuery({queryKey: ["verification"], queryFn: () => api<Invitation[]>("/verification"), enabled: !!invite});
  const [text, setText] = useState("");
  const [media, setMedia] = useState<Media[]>([]);
  const [transcripts, setTranscripts] = useState<string[]>([]);
  const [place, setPlace] = useState<Place | null>(null);
  const [picker, setPicker] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [recording, setRecording] = useState(false);
  const [pendingAudio, setPendingAudio] = useState(0);
  const [language, setLanguage] = useState("");
  const [disclose, setDisclose] = useState<Record<string, boolean>>({});
  const [optimistic, setOptimistic] = useState("");
  const inputFile = useRef<HTMLInputElement>(null);
  const stream = useRef<MediaStream | null>(null);
  const record = useRef<MediaRecorder | null>(null);
  const timer = useRef<number | undefined>(undefined);
  const active = useRef(false);
  const chunks = useRef(0);
  const queue = useRef(Promise.resolve());
  const bottom = useRef<HTMLDivElement>(null);
  const composer = useRef<HTMLTextAreaElement>(null);
  const messages = history.data?.messages || [];
  const greeting = user.name.split(" ")[0];

  useEffect(() => {
    if (messages.length || busy) bottom.current?.scrollIntoView({block: "nearest", behavior: "smooth"});
  }, [messages.length, busy]);
  useEffect(() => () => {
    active.current = false;
    window.clearTimeout(timer.current);
    stream.current?.getTracks().forEach(track => track.stop());
  }, []);

  async function addFiles(files: FileList | null) {
    if (!files?.length) return;
    const selected = Array.from(files).slice(0, Math.max(0, 8 - media.length));
    setError(selected.length < files.length ? "A message can include up to eight files." : "");
    setUploading(true);
    const completed = await Promise.allSettled(selected.map(upload));
    const attached = completed.flatMap(result => result.status === "fulfilled" ? [result.value] : []);
    setMedia(current => [...current, ...attached]);
    const failed = completed.find(result => result.status === "rejected");
    if (failed?.status === "rejected") setError(err(failed.reason));
    const images = attached.filter(item => item.mime.startsWith("image/"));
    const audio = attached.filter(item => item.mime.startsWith("audio/"));
    const tasks = images.map(item => send(`/media/${item.id}/observe`, {}).catch(() => undefined));
    await Promise.all([...tasks, (async () => {
      for (const item of audio) {
        try { await transcribe(item); }
        catch (error) { setError(err(error)); }
      }
    })()]);
    setUploading(false);
  }

  async function transcribe(item: Media) {
    const body = new FormData();
    body.append("media_id", item.id);
    body.append("language", language);
    const result = await api<{id: string; text: string}>("/transcribe", {method: "POST", body});
    setText(current => current.trimEnd() + (current.trim() ? " " : "") + result.text.trim());
    setTranscripts(current => [...current, result.id]);
  }

  function stopRecording() {
    active.current = false;
    window.clearTimeout(timer.current);
    if (record.current?.state === "recording") record.current.stop();
    else stream.current?.getTracks().forEach(track => track.stop());
    setRecording(false);
  }

  function recordSegment() {
    if (!stream.current || !active.current) return;
    const mime = ["audio/webm;codecs=opus", "audio/mp4", "audio/ogg;codecs=opus"].find(MediaRecorder.isTypeSupported);
    const current = new MediaRecorder(stream.current, mime ? {mimeType: mime} : undefined);
    record.current = current;
    const parts: Blob[] = [];
    current.ondataavailable = e => { if (e.data.size) parts.push(e.data); };
    current.onstop = () => {
      if (parts.length) {
        const type = current.mimeType.split(";")[0];
        const extension = type.endsWith("mp4") ? "m4a" : type.endsWith("ogg") ? "ogg" : "webm";
        const file = new File(parts, `voice-segment-${++chunks.current}.${extension}`, {type});
        setPendingAudio(count => count + 1);
        queue.current = queue.current.then(async () => {
          try {
            const item = await upload(file);
            setMedia(items => [...items, item]);
            await transcribe(item);
          } catch (error) {setError(err(error));}
          finally {setPendingAudio(count => count - 1);}
        });
      }
      if (active.current && chunks.current < 8 - media.length) recordSegment();
      else {
        active.current = false;
        stream.current?.getTracks().forEach(track => track.stop());
        setRecording(false);
      }
    };
    current.start();
    timer.current = window.setTimeout(() => {if (current.state === "recording") current.stop();}, 5500);
  }

  async function microphone() {
    if (recording) return stopRecording();
    if (!navigator.mediaDevices || typeof MediaRecorder === "undefined") return setError("Microphone capture is unavailable. Upload an audio file instead.");
    if (media.length === 8) return setError("Remove an attachment before recording more audio.");
    try {
      setError("");
      stream.current = await navigator.mediaDevices.getUserMedia({audio: true});
      active.current = true;
      chunks.current = 0;
      setRecording(true);
      recordSegment();
    } catch (error) {setError(err(error)); stopRecording();}
  }

  async function turn(value = text, options: {text_only?: boolean; restart?: boolean} = {}) {
    if (busy || recording || pendingAudio || uploading) return;
    const outgoing = value.trim();
    if (!outgoing && !media.length && !place && !options.text_only && !options.restart) return;
    setBusy(true); setOptimistic(outgoing || (options.text_only ? "Continue with text only" : options.restart ? "Start a new report" : "Shared evidence"));
    setError("");
    try {
      await send<Message>("/chat", {text: outgoing, media_ids: media.map(x => x.id), transcripts, place, ...options});
      setText(""); setMedia([]); setTranscripts([]); setPlace(null);
      await client.invalidateQueries({queryKey: ["chat"]});
    } catch (error) {setError(err(error));}
    finally {setBusy(false); setOptimistic("");}
  }

  async function approve(preview: Preview) {
    setBusy(true); setError("");
    try {
      await send("/chat/approve", {draft_id: preview.id, approved: true, public: !!disclose[preview.id]});
      await client.invalidateQueries();
    } catch (error) {setError(err(error));}
    finally {setBusy(false);}
  }

  const sendReady = !!(text.trim() || media.length || place) && !busy && !recording && !pendingAudio && !uploading;
  const activeInvitation = invitations.data?.find(row => row.id === invite);
  const latestPreview = [...messages].reverse().find(row => row.role === "assistant")?.preview?.id;
  function dismiss() {setParams({});}
  return <section className="chat-wrap">
    <div className="page-heading chat-title"><div><h1>{admin ? "Department assistant" : "Civic assistant"}</h1>
      <p>{admin ? "Look up complaints, review your queue, and coordinate work." : "Report a local issue, track progress, or ask a question."}</p></div>
      {!admin && messages.length > 0 && <Button variant="outline" disabled={busy} onClick={() => {
        setMedia([]); setText(""); setPlace(null); setTranscripts([]);
        setBusy(true); setError("");
        send("/chat", {restart: true}).then(() => client.invalidateQueries({queryKey: ["chat"]}))
          .catch(error => setError(err(error))).finally(() => setBusy(false));
      }}><Plus size={16}/>New report</Button>}</div>
    <div className={`chat-layout ${admin ? "with-queue" : ""}`}>
    <div className="chat-panel">
      <div className="chat-scroll">
        {history.isPending && <p className="loading">Loading conversation…</p>}
        {history.isError && <Fault message={err(history.error)}/>}
        {!messages.length && !history.isPending && <div className="chat-welcome"><span className="assistant-logo"><Sparkles size={28}/></span>
          <h2>How can I help, {greeting}?</h2>
          <div className="suggestions">{(admin ? adminPrompts : citizenPrompts).map(({icon: Icon, text, prompt}) =>
            <button key={text} onClick={() => turn(prompt)} disabled={busy}><Icon size={17}/>{text}<ArrowRight size={14}/></button>)}</div></div>}
        {messages.map((message, index) => {
          const preview = message.preview;
          const submitted = preview && messages.some(row => row.submitted === preview.id);
          return <div key={index} className={`message ${message.role}`}>
            {message.role === "assistant" && <span className="assistant-logo small"><Sparkles size={17}/></span>}
            <div className="message-content">
              <div className="bubble">{message.text || (message.media_ids?.length ? "Shared evidence" : "Shared location")}
                {!!message.media_ids?.length && <small><Paperclip size={13}/> {message.media_ids.length} attachment(s)</small>}</div>
              {preview && <article className="preview">
                <h3><ShieldCheck size={19}/> Complaint preview</h3><p>{preview.description}</p>
                <dl><div><dt>Location</dt><dd>{preview.location}</dd></div><div><dt>Department</dt><dd>{preview.department}</dd></div>
                <div><dt>Evidence</dt><dd>{preview.evidence_count} file(s)</dd></div></dl>
                {submitted ? <span className="text-success"><Check size={17}/> Submitted</span> :
                  latestPreview === preview.id && <><label className="check"><input type="checkbox" checked={!!disclose[preview.id]}
                    onChange={e => setDisclose(current => ({...current, [preview.id]: e.target.checked}))}/> Show the approximate issue on the public map</label>
                  <Button disabled={busy} onClick={() => approve(preview)}><Check size={16}/>Approve and submit</Button></>}
              </article>}
              {message.needs === "location" && index === messages.length - 1 && <Button variant="outline" onClick={() => setPicker(true)}><MapPin size={16}/>Share location</Button>}
              {message.needs === "consistency" && index === messages.length - 1 && <Button variant="outline" disabled={busy} onClick={() => turn(text, {text_only: true})}>Continue with text only</Button>}
              {!!message.sources?.length && <div className="source-list">{message.sources.map(source =>
                <details key={source.section}><summary>{source.section}</summary><p>{source.text}</p><small>{source.document}</small></details>)}</div>}
              {!!message.items?.length && <div className="chat-issues">{message.items.map(item =>
                <Link to={`?issue=${item.id}`} key={item.id}><span>{item.title || item.id}<small>{item.id} · {item.department}</small></span>
                  <StatusTag status={item.status}/></Link>)}</div>}
            </div>
          </div>;
        })}
        {optimistic && <div className="message user"><div className="bubble">{optimistic}</div></div>}
        {busy && <div className="message assistant"><span className="assistant-logo small"><Sparkles size={17}/></span>
          <div className="bubble thinking" role="status">Working on it…</div></div>}
        <div ref={bottom}/>
      </div>
      <form className="composer" onSubmit={(e: FormEvent) => {e.preventDefault(); void turn();}}>
        <Fault message={error}/>
        {(media.length > 0 || place) && <div className="attachments">{media.map(item =>
          <span key={item.id}>{item.mime.startsWith("image/") ? <FileImage size={15}/> : <AudioLines size={15}/>}
            {item.name}<button type="button" aria-label={`Remove ${item.name}`} onClick={() => setMedia(list => list.filter(x => x.id !== item.id))}><X size={13}/></button></span>)}
          {place && <span><MapPin size={15}/>{place.label}<button type="button" aria-label="Remove location" onClick={() => setPlace(null)}><X size={13}/></button></span>}
        </div>}
        <textarea ref={composer} rows={2} maxLength={4000} value={text} onChange={e => setText(e.target.value)}
          onKeyDown={e => {if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing && sendReady) {e.preventDefault(); void turn();}}}
          aria-label="Message" placeholder={admin ? "Ask about a complaint or department work…" : "Describe an issue or ask a question…"}/>
        <div className="composer-actions">
          <div>
            <input type="file" ref={inputFile} accept="image/jpeg,image/png,image/webp,audio/*" multiple hidden
              onChange={e => {void addFiles(e.target.files); e.target.value = "";}}/>
            {!admin && <>
              <Button type="button" variant="ghost" aria-label="Attach photo or audio" title="Attach photo or audio" disabled={uploading || recording || !!pendingAudio} onClick={() => inputFile.current?.click()}><Paperclip size={19}/></Button>
              <Button type="button" variant="ghost" aria-label={recording ? "Stop recording" : "Record voice"} className={recording ? "recording" : ""}
                disabled={uploading || (!recording && !!pendingAudio)} onClick={microphone}>{recording ? <Square size={17}/> : <Mic size={19}/>}</Button>
              <Button type="button" variant="ghost" aria-label="Share location" title="Share location" onClick={() => setPicker(true)}><MapPin size={19}/></Button>
              <select aria-label="Transcription language" value={language} disabled={recording || !!pendingAudio}
                onChange={e => setLanguage(e.target.value)}><option value="">Auto language</option>{user.languages?.map(code =>
                <option value={code} key={code}>{new Intl.DisplayNames(["en"], {type: "language"}).of(code)}</option>)}</select>
            </>}
          </div>
          {(recording || pendingAudio > 0) && <small role="status">{recording ? "Recording…" : "Transcribing…"}</small>}
          <Button type="submit" disabled={!sendReady} aria-label="Send message"><ArrowUp size={19}/></Button>
        </div>
      </form>
    </div>
    {admin && <aside className="panel assistant-queue"><SectionHead title="Priority queue"/>
      <IssueRows issues={departmentQueue.data?.slice(0, 8) || []} admin onOpen={id => setParams({issue: id})}/>
      <Link className="text-link queue-link" to="/admin/complaints">Open full queue <ArrowRight size={15}/></Link>
    </aside>}
    </div>
    {picker && <LocationPicker value={place} onClose={() => setPicker(false)} onSave={next => {setPlace(next); setPicker(false); composer.current?.focus();}}/>}
    {issue && <IssueDetail id={issue} admin={admin} onClose={dismiss}/>}
    {activeInvitation && <VerificationForm invitation={activeInvitation} onClose={dismiss}/>}
    {invite && !activeInvitation && !invitations.isPending && <Dialog title="Verification invitation" onClose={dismiss}><Fault message="This verification invitation is unavailable."/></Dialog>}
  </section>;
}
