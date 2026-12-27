import { lazy, Suspense } from "react";
import { useLayoutEffect, useEffect, useRef, useState, type ClipboardEvent as ReactClipboardEvent, type FormEvent } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router-dom";
import { CircleUserRound, Upload,  ArrowRight, ArrowUp, AudioLines, Check, LocateFixed, MapPin, MessageSquareText,
  Mic, Paperclip, ShieldCheck, Sparkles, Square, X } from "lucide-react";
import { Button } from "./components/ui/button";
import { api, categories, err, send, upload, type Page, type Notice, type ProviderInfo, type Account, type Invitation, type Media, type Message, type Place, type Pin, type Preview } from "./api";
import { ComplaintEditForm, Dialog, QueryState, Fault, StatusTag } from "./ui";
import { IssueDetail } from "./issues";
const PinMap = lazy(() => import("./issue-map"));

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
  return <Dialog title="Select issue location" onClose={onClose}>
    <form className="form" onSubmit={e => {e.preventDefault(); if (Boolean(lat) !== Boolean(lng)) {
        e.currentTarget.querySelectorAll<HTMLInputElement>("input[type=number]")[lat ? 1 : 0]?.focus();
        return setError("Enter both coordinates.");
      }
      onSave({label: label.trim(), lat: lat ? +lat : null, lng: lng ? +lng : null});}}>
      <label>Street or landmark<input required maxLength={250} value={label} onChange={e => setLabel(e.target.value)} placeholder="e.g. Oak Avenue near the library"/></label>
      <Button type="button" variant="outline" onClick={locate} disabled={finding}><LocateFixed size={16}/>{finding ? "Finding location…" : "Use current location"}</Button>
      <Fault message={error} onDismiss={() => setError("")}/><Button type="submit">Save location</Button>
    </form>
  </Dialog>;
}

function Welcome({name, speech}: {name: string; speech: boolean}) {
  return <div className="message assistant">
    <span className="assistant-logo small"/>
    <div className="bubble">Hi, {name}. What would you like to report?
      <p>{speech ? "Type a message, attach a photo, or speak in your preferred language." : "Describe a local issue or attach a photo to get started."}</p>
    </div>
  </div>;
}

function WaitingDots({label}: {label: string}) {
  return <span className="bubble thinking" role="status">
    <span>{label}</span><span className="waiting-dots" aria-hidden="true"><i/><i/><i/></span>
  </span>;
}

function UserAvatar() {
  return <CircleUserRound className="user-logo" aria-label="You" role="img"/>;
}

type Transcript = {id: string; text: string};
type History = {messages: Message[]; pending: boolean};

const CLIPBOARD_IMAGE_TYPES = new Set(["image/png", "image/jpeg", "image/jpg", "image/webp"]);

function clipboardImageType(type: string) {
  const normalized = type.toLowerCase().split(";", 1)[0];
  return normalized === "image/jpg" ? "image/jpeg" : normalized;
}

function clipboardImageName(file: File, type: string, index: number) {
  const name = file.name.trim();
  if (name && !/^(?:blob|image|pasted[-_ ]?image)(?:\.[a-z0-9]+)?$/i.test(name)) return name;
  const extension = type.split("/")[1] === "jpeg" ? "jpg" : type.split("/")[1];
  return `pasted-image-${Date.now()}${index ? `-${index + 1}` : ""}.${extension}`;
}

function clipboardImages(event: ReactClipboardEvent<HTMLTextAreaElement>) {
  const data = event.clipboardData;
  if (!data) return {files: [] as File[], unsupported: false};
  const candidates: File[] = [];
  let unsupported = false;
  const add = (file: File | null, declaredType = "") => {
    if (!file) return;
    const type = clipboardImageType(file.type || declaredType);
    if (!type.startsWith("image/")) return;
    if (!CLIPBOARD_IMAGE_TYPES.has(type)) {
      unsupported = true;
      return;
    }
    const copy = new File([file], clipboardImageName(file, type, candidates.length), {
      type,
      lastModified: file.lastModified || Date.now(),
    });
    candidates.push(copy);
  };
  for (const item of Array.from(data.items)) {
    if (item.kind === "file") add(item.getAsFile(), item.type);
    else if (item.type.startsWith("image/")) unsupported = true;
  }
  // Browsers usually expose the same files in both collections. Generated
  // screenshot names cannot be used to identify duplicates.
  if (!candidates.length) {
    for (const file of Array.from(data.files)) add(file);
  }
  return {files: candidates, unsupported};
}

// Each mounted chat has its own attachment and recording state.
function useChatDraft() {
  return {
    text: useState(""), media: useState<Media[]>([]),
    transcripts: useState<Record<string, Transcript>>({}), place: useState<Place | null>(null),
    busy: useState(false), pendingAudio: useState(false), uploading: useState(false), error: useState(""),
    optimistic: useState(""), failed: useState<File[]>([]), progress: useState(""),
  };
}

export function ChatPage({user, threadId}: {user: Account; threadId: string}) {
  const draft = useChatDraft();
  const query = "?thread=" + encodeURIComponent(threadId);
  const [opened] = useState(Date.now);
  const client = useQueryClient();
  const [params, setParams] = useSearchParams();
  const issue = params.get("issue");
  const [editingPreview, setEditingPreview] = useState<Preview>();
  const invite = params.get("verify");
  const admin = user.role === "admin";
  const briefing = useQuery({queryKey: ["issues", "summary"], queryFn: () => api<Record<string, number>>("/complaint-summary"), enabled: admin});
  const history = useQuery({queryKey: ["chat", threadId], queryFn: () => api<History>("/chat" + query)});
  const invitations = useQuery({queryKey: ["verification"], queryFn: () => api<Invitation[]>("/verification"), enabled: !!invite});
  const updates = useQuery({queryKey: ["notifications", 1],
    queryFn: () => api<Page<Notice> & {unread: number}>("/notifications?page=1"), refetchInterval: 30000});
  const [text, setText] = draft.text;
  const [media, setMedia] = draft.media;
  const [transcripts, setTranscripts] = draft.transcripts;
  const [place, setPlace] = draft.place;
  const [picker, setPicker] = useState(false);
  const [error, setError] = draft.error;
  const [busy, setBusy] = draft.busy;
  const [uploading, setUploading] = draft.uploading;
  const [progress, setProgress] = draft.progress;
  const [failed, setFailed] = draft.failed;
  const [announcement, setAnnouncement] = useState("");
  const [activity, setActivity] = useState("");
  const services = useQuery({queryKey: ["providerInfo"], queryFn: () => api<ProviderInfo>("/me/providers")});
  const speech = services.data?.routes.asr[0];
  const [seconds, setSeconds] = useState(0);

  const maxBytes = (services.data?.audio_mb || 1) * 1024 * 1024;
  const [recording, setRecording] = useState(false);
  const [pendingAudio, setPendingAudio] = draft.pendingAudio;
  const [language, setLanguage] = useState(() => user.languages?.find(code => code === localStorage.getItem("amal-language")) || "");
  const [pinDraft, setPinDraft] = useState<{id: string; pin?: Pin}>();
  const [disclose, setDisclose] = useState<Record<string, boolean>>({});
  const [slowTurn, setSlowTurn] = useState(false);
  useEffect(() => {
    if (!busy) { setSlowTurn(false); return; }
    const timer = window.setTimeout(() => setSlowTurn(true), 8000);
    return () => window.clearTimeout(timer);
  }, [busy]);
  const [turnError, setTurnError] = useState("");
  const [optimistic, setOptimistic] = draft.optimistic;
  const inputFile = useRef<HTMLInputElement>(null);
  const stream = useRef<MediaStream | null>(null);
  const record = useRef<MediaRecorder | null>(null);
  const handledPastes = useRef(new WeakSet<Event>());
  useEffect(() => {
    if (!recording) return;
    const interval = window.setInterval(() => setSeconds(value => value + 1), 1000);
    return () => window.clearInterval(interval);
  }, [recording]);
  const mounted = useRef(true);
  const requestingMic = useRef(false);
  const bottom = useRef<HTMLDivElement>(null);
  const composer = useRef<HTMLTextAreaElement>(null);
  useLayoutEffect(() => {
    const field = composer.current;
    if (!field) return;
    function resize() {
      if (!field) return;
      field.style.height = "auto";
      field.style.height = field.scrollHeight + "px";
      field.style.overflowY = field.scrollHeight > field.clientHeight ? "auto" : "hidden";
    }
    resize();
    let width = field.clientWidth;
    const observer = new ResizeObserver(() => {
      if (field.clientWidth !== width) {
        width = field.clientWidth;
        resize();
      }
    });
    observer.observe(field.parentElement!);
    return () => observer.disconnect();
  }, [text]);
  const messages = history.data?.messages || [];
  const notices: Message[] = (updates.data?.items || []).filter(n => !n.read && (threadId === "main" || Date.parse(n.at) >= (messages.length ? Date.parse(messages[0].at) : opened)) && !messages.some(m =>
    m.submitted && m.items?.some(item => item.id === n.complaint_id) && /was submitted|was linked/.test(n.message)
  )).map(n => {
    const help = n.target === "verification" ? " Attach a current photo and reply “fixed” or “still broken”." :
      n.message.includes("submitted resolution evidence") ? " Reply “fixed”, “still broken”, or “request community verification”. You can attach a photo with your reply." : "";
    return {role: "assistant", at: n.at, action: n.target === "verification" && n.invitation ? {label: "Review invitation", verify: n.invitation} : n.target === "complaint" ? {label: "Open complaint", issue: n.complaint_id} : undefined, text: n.message + (n.message.includes(n.complaint_id) ? "" : " · " + n.complaint_id) + help};
  });
  const thread = [...messages, ...notices].sort((a,b) => Date.parse(a.at) - Date.parse(b.at));
  const greeting = user.name.split(" ")[0];

  const followLatest = useRef(true);
  useLayoutEffect(() => {
    const panel = bottom.current?.parentElement;
    if (panel && followLatest.current) panel.scrollTop = panel.scrollHeight;
  }, [messages.length, busy, slowTurn, turnError, uploading, progress, notices[0]?.at, history.isPending, invite, invitations.data]);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      if (record.current) record.current.onstop = null;
      stream.current?.getTracks().forEach(track => track.stop());
    };
  }, []);

  async function addFiles(files: FileList | File[] | null) {
    if (!files?.length || uploading || busy) return;
    followLatest.current = true;
    const selected = Array.from(files).slice(0, Math.max(0, 8 - media.length));
    setError(selected.length < files.length ? "You can attach up to eight files per message." : "");
    setUploading(true);
    setFailed([]);
    const photos: Media[] = [];
    // Keep a photo in the composer until the resident can explain what it shows.
    // An active complaint draft can still accept a photo as a standalone reply.
    const shareWithDraft = !!history.data?.pending && !admin && !invite && !issue && !text.trim() && !media.length;
    try {
      for (const file of selected) {
        setProgress("Uploading evidence");
        let item: Media;
        try { item = await upload(file); }
        catch (reason) {
          setFailed(list => [...list, file]);
          setError(err(reason));
          continue;
        }
        if (item.mime.startsWith("image/")) photos.push(item);
        else setMedia(current => [...current, item]);
        try {
          if (item.mime.startsWith("image/")) {
            if (!shareWithDraft) continue;
            setProgress("Analysing photo evidence");
            await send(`/media/${item.id}/observe`, {});
          } else if (speech) {
            setProgress("Transcribing audio evidence");
            const body = new FormData();
            body.append("media_id", item.id);
            body.append("language", language);
            const result = await api<Transcript>("/transcribe", {method: "POST", body});
            setText(current => [current.trimEnd(), result.text.trim()].filter(Boolean).join(" "));
            setTranscripts(current => ({...current, [item.id]: result}));
          } else setError("Audio attached without a transcript. Type a description or ask your administrator to configure speech.");
        } catch { setError("Evidence was attached. If analysis failed, you can retry or add a written description."); }
      }
    } finally { setUploading(false); setProgress(""); }
    if (!photos.length) return;
    if (!shareWithDraft || photos.length !== selected.length || history.error || recording || pendingAudio) {
      setMedia(current => [...current, ...photos]);
    } else await turn("", {}, {files: photos});
  }

  async function paste(event: ReactClipboardEvent<HTMLTextAreaElement>) {
    // React may replay a native event in development. Guard the event itself,
    // while leaving the browser's normal text paste untouched.
    if (handledPastes.current.has(event.nativeEvent)) return;
    handledPastes.current.add(event.nativeEvent);
    const result = clipboardImages(event);
    if (result.files.length) {event.preventDefault(); await addFiles(result.files);}
    if (result.unsupported) setError("Pasted image format is not supported. Use PNG, JPEG, or WebP.");
  }

  function removeFile(item: Media) {
    const transcript = transcripts[item.id];
    if (transcript && text.includes(transcript.text.trim()) &&
        window.confirm("Remove the transcript from the message too? Cancel keeps the text.")) {
      const index = text.lastIndexOf(transcript.text.trim());
      setText((text.slice(0, index) + text.slice(index + transcript.text.trim().length)).trim());
    }
    setTranscripts(current => {
      const next = {...current};
      delete next[item.id];
      return next;
    });
    setMedia(list => list.filter(x => x.id !== item.id));
  }

  function cancelRecording() {
    if (record.current) record.current.onstop = null;
    stopRecording();
    setRecording(false);
  }

  function stopRecording() {
    if (record.current?.state === "recording") record.current.stop();
    stream.current?.getTracks().forEach(track => track.stop());
  }

  async function microphone() {
    if (recording) return stopRecording();
    if (requestingMic.current || pendingAudio || busy) return;
    if (!speech || services.error) return setError("Voice input is unavailable. You can still type your message.");
    setSeconds(0);
    if (!navigator.mediaDevices || typeof MediaRecorder === "undefined") {
      return setError("This browser does not support microphone recording.");
    }
    requestingMic.current = true;
    setError("");
    try {
      const input = await navigator.mediaDevices.getUserMedia({audio: true});
      if (!mounted.current) {
        input.getTracks().forEach(track => track.stop());
        return;
      }
      stream.current = input;
      const mime = ["audio/webm;codecs=opus", "audio/mp4", "audio/ogg;codecs=opus"]
        .find(type => MediaRecorder.isTypeSupported(type));
      const current = new MediaRecorder(input, mime ? {mimeType: mime} : undefined);
      record.current = current;
      const parts: Blob[] = [];
      let size = 0;
      current.ondataavailable = e => {
        if (!e.data.size) return;
        parts.push(e.data);
        size += e.data.size;
        if (size >= maxBytes * .93 && current.state === "recording") current.stop();
      };
      current.onstop = async () => {
        input.getTracks().forEach(track => track.stop());
        setRecording(false);
        setPendingAudio(true);
        try {
          if (!parts.length) throw new Error("No audio recorded. Try again.");
          const type = current.mimeType.split(";")[0];
          const extension = type.endsWith("mp4") ? "m4a" : type.endsWith("ogg") ? "ogg" : "webm";
          if (size > maxBytes) throw new Error("Recording exceeded the size limit. Try a shorter message.");
          const body = new FormData();
          body.append("file", new Blob(parts, {type}), `voice.${extension}`);
          body.append("language", language);
          const result = await api<{text: string}>("/dictate", {method: "POST", body});
          if (!result.text.trim()) throw new Error("No speech detected. Try again or type your message.");
          setText(current => [current.trimEnd(), result.text.trim()].filter(Boolean).join(" "));
        } catch (error) {
          setError(err(error));
        } finally {
          setPendingAudio(false);
          composer.current?.focus();
        }
      };
      current.start(500);
      setRecording(true);
    } catch (error) {
      stream.current?.getTracks().forEach(track => track.stop());
      setError(err(error));
    } finally {
      requestingMic.current = false;
    }
  }

  async function turn(value = text, options: {text_only?: boolean; restart?: boolean} = {}, shared?: {files?: Media[]; place?: Place}) {
    if (busy || recording || pendingAudio || (uploading && !shared) || text.length > 4000 || !history.data || history.error) return;
    const outgoing = value.trim();
    const outgoingMedia = shared ? shared.files ?? [] : media;
    const outgoingPlace = shared ? shared.place ?? null : place;
    setTurnError("");
    setAnnouncement("");
    if (!outgoing && !outgoingMedia.length && !outgoingPlace && !options.text_only && !options.restart) return;
    followLatest.current = true;
    setActivity(activeInvitation ? "Checking your verification" : admin ? "Checking department records" : latestPreview && /^(?:yes|submit|approve)/i.test(outgoing) ? "Checking similar reports and submitting your complaint" : latestPreview ? "Processing your response" : "Reviewing your message and routing details");
    setBusy(true); setOptimistic(outgoing || (media.length ? "Shared evidence" : options.text_only ? "Continue with text only" : options.restart ? "Start a new report" : ""));
    setError("");
    try {
      const sharing = !!latestPreview && !!disclose[latestPreview];
      const prompt = activeInvitation && !outgoing.includes("CV-") ? activeInvitation.complaint_id + " " + outgoing : outgoing;
      const reply = await send<Message>("/chat" + query, {text: prompt, public: sharing, pin: sharing && pinDraft?.id === latestPreview ? pinDraft?.pin : undefined, media_ids: outgoingMedia.map(x => x.id),
        transcripts: outgoingMedia.flatMap(item => transcripts[item.id] ? [transcripts[item.id].id] : []), place: outgoingPlace, ...options}, "POST", crypto.randomUUID?.());
      setAnnouncement(reply.text);
      if (!shared) {setText(""); setMedia([]); setTranscripts({}); setPlace(null); setFailed([]);}
      await client.invalidateQueries();
      if (activeInvitation) dismiss();
    } catch (error) {
      const files = shared?.files;
      if (files) setMedia(current => [...current, ...files]);
      setTurnError(err(error));
    }
    finally {setBusy(false); setOptimistic("");}
  }

  async function approve(preview: Preview) {
    followLatest.current = true;
    setActivity("Checking similar reports and submitting your complaint");
    setBusy(true); setError("");
    try {
      const reply = await send<Message>("/chat/approve" + query, {draft_id: preview.id, approved: true, public: !!disclose[preview.id],
        pin: disclose[preview.id] && pinDraft?.id === preview.id ? pinDraft.pin : undefined, place: place || undefined});
      setAnnouncement(reply.text);
      setPlace(null);
      await client.invalidateQueries();
    } catch (error) {setError(err(error));}
    finally {setBusy(false);}
  }

  const sendReady = !!history.data && !history.error && text.length <= 4000 && !!(text.trim() || media.length || place) && !busy && !recording && !pendingAudio && !uploading;
  const automaticLocationAttempt = useRef<string | undefined>(undefined);
  const lastMessage = messages.at(-1);
  useEffect(() => {
    if (admin || busy || uploading || recording || pendingAudio || lastMessage?.needs !== "location" ||
      automaticLocationAttempt.current === lastMessage.at ||
      localStorage.getItem(`jansetu-auto-location:${user.email}`) !== "true" ||
      !navigator.geolocation || !navigator.permissions) return;
    automaticLocationAttempt.current = lastMessage.at;
    let cancelled = false;
    void navigator.permissions.query({name: "geolocation"}).then(permission => {
      if (cancelled || permission.state !== "granted") return;
      navigator.geolocation.getCurrentPosition(({coords}) => {
        if (!cancelled) void turn("", {}, {place: {label: "Current location", lat: coords.latitude, lng: coords.longitude}});
      }, () => undefined, {timeout: 12000, maximumAge: 30000});
    }).catch(() => undefined);
    return () => {cancelled = true;};
  }, [admin, busy, uploading, recording, pendingAudio, lastMessage?.at, lastMessage?.needs, user.email]);
  const activeInvitation = invitations.data?.find(row => row.id === invite && row.state === "pending");
  const latestPreview = messages.at(-1)?.preview?.id;
  function dismiss() {
    const next = new URLSearchParams(params);
    next.delete("issue"); next.delete("verify"); next.delete("edit");
    setParams(next, {replace:true});
  }
  return <section className="chat-wrap">
    <div className="chat-layout">
    <div className="chat-panel">
      <div className="chat-scroll" onScroll={event => {
        const panel = event.currentTarget;
        followLatest.current = panel.scrollHeight - panel.scrollTop - panel.clientHeight < 80;
      }}>
        <div className="sr-only" role="status" aria-live="polite">{announcement}</div>
        <QueryState query={history}/>
        {!admin && !messages.length && history.data && !history.error && !busy && !services.isPending && <Welcome name={greeting} speech={!!speech}/>}
        {admin && !messages.length && !history.isPending && <div className="message assistant">
          <span className="assistant-logo small"/>
          <div className="message-content">
            <div className="bubble">Hi, {greeting}.
              {briefing.data && <p>{briefing.data.NotResolved + briefing.data.WorkInProgress} active · {briefing.data.AdminVerified} awaiting verification</p>}
            </div>
            <div className="suggestions">{adminPrompts.map(({icon: Icon, text, prompt}) =>
              <button key={text} onClick={() => turn(prompt)} disabled={busy}><Icon size={17}/>{text}<ArrowRight size={14}/></button>)}</div>
          </div>
        </div>}
        {thread.map((message, index) => {
          const preview = message.preview;
          const pending = preview && message === messages.at(-1) && latestPreview === preview.id;
          return <div key={index} className={`message ${message.role}`}>
            {message.role === "assistant" && <span className="assistant-logo small"><Sparkles size={17}/></span>}
            <div className="message-content">
              <div className="bubble">{!preview && (message.text || (message.media_ids?.length ? "Shared evidence" : "Shared location"))}
                {!!message.media_ids?.length && <small><Paperclip size={13}/> {message.media_ids.length} attachment{message.media_ids.length === 1 ? "" : "s"}</small>}
              {preview && <article className="preview">
                <h3><ShieldCheck size={19}/> Complaint preview</h3>
                <p>{preview.description}</p>
                <dl><div><dt>Location</dt><dd>{(pending && place?.label) || preview.location}</dd></div><div><dt>Department</dt><dd>{preview.department}</dd></div>
                {preview.evidence_count > 0 && <div><dt>Evidence</dt><dd>{preview.evidence_count} {preview.evidence_count === 1 ? "file" : "files"}</dd></div>}</dl>
                {pending && <>
                  <Button type="button" variant="outline" disabled={busy || uploading} onClick={() => setEditingPreview(preview)}>Edit complaint</Button>
                  <label className="check"><input type="checkbox" checked={!!disclose[preview.id]}
                    onChange={e => setDisclose(current => ({...current, [preview.id]: e.target.checked}))}/> Show the approximate issue on the public map</label>
                  {disclose[preview.id] && <><Button type="button" variant="outline" onClick={() => setPinDraft({id: preview.id})}>Choose public map pin</Button>
                    {pinDraft?.id === preview.id && <Suspense fallback={<p>Loading map…</p>}><PinMap issues={[]} compact
                      selectedPin={pinDraft.pin} onPick={pin => setPinDraft({id: preview.id, pin})}/></Suspense>}</>}
                   <Button disabled={busy || (!!disclose[preview.id] && !preview.has_coordinates && !(place && place.lat !== null && place.lng !== null) &&
                    !(pinDraft?.id === preview.id && pinDraft.pin))} onClick={() => approve(preview)}><Check size={16}/>Approve and submit</Button></>}
              </article>}</div>
              {message.needs === "location" && message === messages.at(-1) && <Button className="share-location" disabled={busy} onClick={() => setPicker(true)}><MapPin size={16}/>Share location</Button>}
              {message.needs === "consistency" && message === messages.at(-1) && <Button variant="outline" disabled={busy} onClick={() => turn(text, {text_only: true})}>Continue with text only</Button>}
              {message.action && <Button variant="outline" asChild><Link to={`?${new URLSearchParams({
                thread: threadId, ...(message.action.verify ? {verify: message.action.verify} : {issue: message.action.issue!, ...(message.action.edit ? {edit: "1"} : {})}),
              })}`}>{message.action.label}<ArrowRight size={16}/></Link></Button>}
              {!admin && message.submitted && message.items?.[0] && <Button variant="outline" asChild>
                <Link to={`?${new URLSearchParams({thread: threadId, issue: message.items[0].id})}`}>View complaint</Link>
              </Button>}
              {!message.submitted && !!message.items?.length && <div className="chat-issues">{message.items.map(item =>
                <Link to={`?${new URLSearchParams({...Object.fromEntries(params), issue:item.id})}`} key={item.id}><span>{item.title || item.id}<small>{item.id} · {item.department}{admin && item.priority != null ? " · Priority " + item.priority : ""}</small></span>
                  <StatusTag status={item.status}/></Link>)}</div>}
            </div>
            {message.role === "user" && <UserAvatar/>}
          </div>;
        })}
        {activeInvitation && <div className="message assistant"><span className="assistant-logo small"/>
          <div className="bubble">{activeInvitation.complaint_id} · {activeInvitation.department}
            <p>Attach a current photo and reply “fixed” or “still broken” with any details after a comma.</p>
            {activeInvitation.photos.map(id => <a key={id} href={"/api/media/" + id} target="_blank" rel="noreferrer">View repair photo </a>)}
            <button type="button" className="text-link" onClick={dismiss}>Cancel</button></div></div>}
        {optimistic && <div className="message user"><div className="bubble">{optimistic}</div><UserAvatar/></div>}
        {(busy || uploading) && <div className="message assistant"><span className="assistant-logo small"><Sparkles size={17}/></span>
          {slowTurn ? <div className="bubble" role="status">This is taking longer than usual. I’m still waiting for a response.</div>
            : <WaitingDots label={uploading ? progress || "Preparing evidence" : activity || "JanSetu is preparing a reply"}/>}</div>}
        {turnError && <div className="message assistant"><span className="assistant-logo small"/>
          <div className="bubble" role="alert">{turnError}</div></div>}
        <div ref={bottom}/>
      </div>
      <form className="composer" onSubmit={(e: FormEvent) => {e.preventDefault(); void turn();}}>
        {(recording || pendingAudio) && <div className="voice-card">
          <span className="assistant-logo small"/>
          <div>{recording ? <>Recording · {seconds}s <span className="recording-wave" aria-hidden="true"><i/><i/><i/><i/><i/></span>
            <small>Stop to transcribe. You can edit the text before sending.</small>
            <button type="button" className="text-link" onClick={cancelRecording}>Cancel recording</button>
          </> : "Transcribing audio"}</div>
          {recording
            ? <button type="button" className="voice-stop" aria-label="Stop and transcribe" onClick={stopRecording}>
                <Square size={15} fill="currentColor"/>
              </button>
            : <WaitingDots label="Preparing transcript"/>}
        </div>}
        <Fault message={error} onDismiss={() => setError("")}/>
        {!!failed.length && <div className="upload-errors">{failed.length} {failed.length === 1 ? "attachment failed" : "attachments failed"}
          <button type="button" disabled={busy || uploading} onClick={() => addFiles(failed)}>Retry</button>
          <button type="button" onClick={() => setFailed([])}>Dismiss</button></div>}
        {text.length >= 3800 && <small role="status">{text.length}/4000 {text.length > 4000 && "Shorten the message before sending."}</small>}
        {(media.length > 0 || place) && <div className="attachments">{media.map((item, index) =>
          <span key={item.id}>{item.mime.startsWith("image/") ? <img src={`/api/media/${item.id}`} alt=""/> : <AudioLines size={15}/>}
            {item.mime.startsWith("image/") ? "Photo" : "Audio"} {index + 1}<button type="button" aria-label={`Remove attachment ${index + 1}`} disabled={busy || uploading} onClick={() => removeFile(item)}><X size={13}/></button></span>)}
          {place && <span><MapPin size={15}/>{place.label}<button type="button" aria-label="Remove location" disabled={busy} onClick={() => setPlace(null)}><X size={13}/></button></span>}
        </div>}
        <div className="composer-left">
          <input type="file" ref={inputFile} accept="image/jpeg,image/png,image/webp,audio/*" multiple hidden
            onChange={e => {void addFiles(e.target.files); e.target.value = "";}}/>
          <Button type="button" variant="ghost" aria-label="Attach photo or audio" title="Attach photo or audio" disabled={busy || uploading || recording || !!pendingAudio} onClick={() => inputFile.current?.click()}><Upload size={17}/></Button>
          <Button type="button" variant="ghost" aria-label="Share location" title="Share location" onClick={() => setPicker(true)}><MapPin size={17}/></Button>
        </div>
        <textarea ref={composer} rows={1} readOnly={busy} aria-invalid={text.length > 4000} value={text} onChange={e => setText(e.target.value)} onPaste={paste}
          onKeyDown={e => {if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing && sendReady) {e.preventDefault(); void turn();}}}
          aria-label="Message" placeholder={admin ? "Ask about a complaint or department work…" : "Type or Speak out your query"}/>
        <div className="composer-actions">
          <div>
              <Button type="button" variant="ghost" aria-label={recording ? "Stop recording" : "Record voice"} className={recording ? "recording" : ""}
                title={speech ? "Dictate a message" : "Voice input is unavailable"} disabled={busy || uploading || pendingAudio || services.isPending} onClick={microphone}>{recording ? <Square size={14} fill="currentColor"/> : <Mic size={19}/>}</Button>
              <select aria-label="Speech language" value={language} disabled={recording || !!pendingAudio}
                onChange={event => {
                  setLanguage(event.target.value);
                  localStorage.setItem("amal-language", event.target.value);
                }}>
                <option value="">Auto</option>
                {user.languages?.map(code => <option value={code} key={code}>{new Intl.DisplayNames(["en"], {type:"language"}).of(code)}</option>)}
              </select>
          </div>
          <Button type="submit" disabled={!sendReady} aria-label="Send message"><ArrowUp size={19}/></Button>
        </div>
      </form>
    </div>
    </div>
    {picker && <LocationPicker value={place} onClose={() => setPicker(false)} onSave={next => {setPicker(false); if (admin) setPlace(next); else void turn("", {}, {place: next}); composer.current?.focus();}}/>}
    {editingPreview && <Dialog title="Edit complaint preview" onClose={() => setEditingPreview(undefined)}>
      <ComplaintEditForm description={editingPreview.description} location={editingPreview.location}
        onCancel={() => setEditingPreview(undefined)} onSave={async (description, location) => {
          const reply = await send<Message>(`/chat/drafts/${editingPreview.id}${query}`, {description, location}, "PUT");
          followLatest.current = true;
          setPlace(null);
          if (reply.preview && disclose[editingPreview.id]) {
            const nextId = reply.preview.id;
            setDisclose(current => ({...current, [nextId]: true}));
            if (pinDraft?.id === editingPreview.id && location === editingPreview.location) {
              setPinDraft({id: nextId, pin: pinDraft.pin});
            } else setPinDraft(undefined);
          } else setPinDraft(undefined);
          setEditingPreview(undefined);
          setAnnouncement(reply.text);
          await client.invalidateQueries({queryKey: ["chat"]});
        }}/>
    </Dialog>}
    {issue && <IssueDetail key={`${issue}:${params.get("edit")}`} id={issue} admin={admin} onClose={dismiss}
      chatThread={threadId} openEditor={params.get("edit") === "1"}/>}

    {invite && invitations.error && <Dialog title="Verification invitation" onClose={dismiss}><QueryState query={invitations}/></Dialog>}
    {invite && !activeInvitation && !invitations.error && !invitations.isPending && <Dialog title="Verification invitation" onClose={dismiss}><Fault message="This verification invitation is unavailable."/></Dialog>}
  </section>;
}
