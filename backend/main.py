import re
import asyncio
import hashlib
import json
import logging
import os
import secrets
from contextlib import asynccontextmanager
from datetime import timedelta, timezone
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, File, Form, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pwdlib import PasswordHash
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as OrmSession

from . import admin_chat, agent, approval, providers
from .db import (
    DEMO, ROOT, SERVERLESS, AdminInviteUse, Membership, MediaPayload, Audit, Complaint, Content, Conversation, ChatThread, Draft, Evidence, LoginSession, Media,
    Notification, Operation, Preference, Report, ProviderSetting, Session, Timeline, User, Verification, now,
)
from .map_region import SOUTH_INDIA_BOUNDS, in_south_india
from .schemas import (
    Action, AdminRegister, Approval, Chat, CommunityResponse, ComplaintEdit, Credential,
    FiledComplaintEdit, Login, MapPin, Preferences, Register, Settings,
)
from .services import (
    DEPARTMENTS, MEDIA_ROOT, SPEECH_LANGUAGES, attach, audit, bad, can_edit_complaint, can_publish_pin, config, current_resolution, details,
    evidence_json, get_issue, issue_json, maintenance, media_bytes, media_for, notify_department, provenance,
    query_queue, request_community, require, resolution_event, scope, submit_draft, transition,
)

logger = logging.getLogger("civicdesk")
passwords = PasswordHash.recommended()
dummy_password = passwords.hash(secrets.token_urlsafe(24))
COOKIE = "civic_session"


async def worker():
    while True:
        try:
            await asyncio.to_thread(run_maintenance)
        except Exception:
            logger.exception("Scheduled maintenance failed")
        await asyncio.sleep(60)


def run_maintenance():
    with Session.begin() as db:
        maintenance(db)


@asynccontextmanager
async def lifespan(_):
    if SERVERLESS:
        yield
        return
    MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
    task = asyncio.create_task(worker())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


app = FastAPI(title="CivicDesk API", lifespan=lifespan, docs_url="/api/docs" if DEMO else None,
              redoc_url=None, openapi_url="/api/openapi.json" if DEMO else None)


@app.middleware("http")
async def protect_browser(request, call_next):
    if request.url.path.startswith("/api/") and request.method not in {"GET", "HEAD", "OPTIONS"}:
        origin = request.headers.get("origin")
        allowed = {request.url.netloc, "localhost:5173", "127.0.0.1:5173"} if DEMO else {request.url.netloc}
        if origin and (urlsplit(origin).netloc not in allowed or urlsplit(origin).scheme not in {"https", "http"}):
            return JSONResponse({"detail": "This origin is not authorised."}, 403)
        if not DEMO and request.url.scheme != "https":
            return JSONResponse({"detail": "HTTPS is required."}, 403)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "private, no-store"
    return response


def database():
    with Session() as db:
        yield db


Db = Annotated[OrmSession, Depends(database)]


def utc(value):
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def identify(request: Request, db: Db):
    token = request.cookies.get(COOKIE)
    if not token:
        bad("Sign in to continue.", 401)
    login = db.get(LoginSession, hashlib.sha256(token.encode()).hexdigest())
    if not login or utc(login.expires) <= now():
        bad("Your session has expired. Sign in again.", 401)
    return db.get(User, login.user_id)


async def current_account(user: Annotated[User, Depends(identify)]):
    token = providers.account_id.set(user.id)
    try:
        yield user
    finally:
        providers.account_id.reset(token)


Account = Annotated[User, Depends(current_account)]


def developer(user: Account):
    if user.role != "admin" or not user.developer:
        bad("Developer configuration permission is required.", 403)
    return user


Developer = Annotated[User, Depends(developer)]


def identity(db, user):
    return {"name": user.name, "email": user.email, "role": user.role, "developer": user.developer,
            "departments": [DEPARTMENTS[key] for key in db.scalars(scope(db, user))], "demo": DEMO,
            "languages": config(db)["languages"].split(",")}


def session_cookie(db, user, request, response):
    previous = request.cookies.get(COOKIE)
    if previous:
        row = db.get(LoginSession, hashlib.sha256(previous.encode()).hexdigest())
        if row:
            db.delete(row)
    token = secrets.token_urlsafe(32)
    db.add(LoginSession(id=hashlib.sha256(token.encode()).hexdigest(), user_id=user.id,
                        expires=now() + timedelta(hours=12)))
    response.set_cookie(COOKIE, token, httponly=True, secure=not DEMO or request.url.scheme == "https",
                        samesite="strict", max_age=43200)
    db.commit()
    return identity(db, user)


@app.get("/api/meta")
def meta():
    return {
        "demo": DEMO, "delivery": "demo simulation" if DEMO else "in-app only",
        "map_tiles": {
            "url": os.getenv("MAP_TILE_URL") or "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
            "attribution": os.getenv("MAP_TILE_ATTRIBUTION") or "© OpenStreetMap contributors",
            "attribution_url": os.getenv("MAP_TILE_ATTRIBUTION_URL") or "https://www.openstreetmap.org/copyright",
        },
    }


@app.post("/api/auth/login")
def login(payload: Login, request: Request, response: Response, db: Db):
    user = db.scalar(select(User).where(User.email == payload.email.lower()))
    verified = passwords.verify(payload.password, user.password if user else dummy_password)
    if not user or not verified:
        bad("Incorrect password." if user else "This email is not registered. Create an account to continue.", 401)
    return session_cookie(db, user, request, response)


@app.post("/api/auth/register", status_code=201)
def register(payload: Register, request: Request, response: Response, db: Db):
    if len(payload.password) < 12:
        bad("Use at least 12 characters for your password.", 422)
    user = User(name=payload.name, email=payload.email.lower(), password=passwords.hash(payload.password))
    db.add(user)
    try:
        db.flush()
        return session_cookie(db, user, request, response)
    except IntegrityError:
        bad("An account already uses that email.", 409)


@app.post("/api/auth/register-admin", status_code=201)
def register_admin(payload: AdminRegister, request: Request, response: Response, db: Db):
    if len(payload.password) < 12:
        bad("Use at least 12 characters for your password.", 422)
    digest = hashlib.sha256(payload.invitation.encode()).hexdigest()
    department = json.loads(os.getenv("ADMIN_INVITE_HASHES") or "{}").get(digest)
    if department not in DEPARTMENTS or db.get(AdminInviteUse, digest):
        bad("This invite code is invalid or has already been used.", 403)
    if payload.department and payload.department != department:
        bad("The selected department does not match this invite code.", 403)
    user = User(name=payload.name, email=payload.email.lower(), password=passwords.hash(payload.password),
                role="admin", developer=False)
    db.add(user)
    try:
        db.flush()
    except IntegrityError:
        bad("An account already uses that email.", 409)
    db.add(Membership(user_id=user.id, department_id=department))
    # The unique digest consumes the code atomically, even on simultaneous signups.
    db.add(AdminInviteUse(digest=digest, user_id=user.id))
    try:
        db.flush()
    except IntegrityError:
        bad("This invite code is invalid or has already been used.", 403)
    audit(db, user, "admin_registered", user.id, department=department)
    return session_cookie(db, user, request, response)


@app.post("/api/auth/logout")
def logout(request: Request, response: Response, db: Db, user: Account):
    row = db.get(LoginSession, hashlib.sha256(request.cookies[COOKIE].encode()).hexdigest())
    db.delete(row)
    db.commit()
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.get("/api/me")
def me(db: Db, user: Account):
    return identity(db, user)


@app.get("/api/complaints")
def list_issues(db: Db, user: Account, status: str = "", category: str = "",
                sort: str = "priority", days: int = Query(0, ge=0, le=365),
                page: int | None = Query(None, ge=1)):
    query = query_queue(db, user)
    if status:
        query = query.where(Complaint.status == status)
    if category:
        query = query.where(Complaint.category == category)
    if days:
        since = now() - timedelta(days=days)
        if user.role == "citizen":
            query = query.where(Complaint.id.in_(select(Report.complaint_id).where(
                Report.user_id == user.id, Report.created_at >= since)))
        else:
            query = query.where(Complaint.created_at >= since)
    order = (Complaint.updated_at.desc(),) if sort == "recent" or user.role == "citizen" else (
        Complaint.priority.desc(), Complaint.sla_flag.desc(), Complaint.created_at, Complaint.updated_at.desc())
    ordered = query.order_by(*order, Complaint.id)
    if page is None:
        return [issue_json(db, issue) for issue in db.scalars(ordered.limit(250))]
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(ordered.limit(25).offset((page - 1) * 25))
    return {"total": total, "items": [issue_json(db, issue) for issue in rows]}


@app.get("/api/complaint-summary")
def complaint_summary(db: Db, user: Account):
    scoped = query_queue(db, user).subquery()
    columns = scoped.c
    counts = db.execute(select(
        func.count().label("total"),
        func.count().filter(columns.priority >= 65).label("high"),
        func.count().filter(columns.sla_flag.is_(True), columns.status.in_(["NotResolved", "WorkInProgress"])).label("overdue"),
        *(func.count().filter(columns.status == name).label(name)
          for name in ("NotResolved", "WorkInProgress", "AdminVerified", "Completed"))
    )).mappings().one()
    return dict(counts)


@app.get("/api/complaints/{key}")
def view_issue(key: str, db: Db, user: Account):
    issue = get_issue(db, user, key)
    result = details(db, user, issue)
    if user.role == "admin":
        event = unchecked_repair(db, issue)
        if event:
            result["unchecked_repair"] = event.id
    return result


@app.put("/api/complaints/{key}/public-pin")
def publish_pin(key: str, payload: MapPin, db: Db, user: Account):
    issue = get_issue(db, user, key, write=True)
    if not can_publish_pin(db, user, issue):
        bad("Only the original reporter can publish this map pin.", 403)
    if not in_south_india(payload.lat, payload.lng):
        bad("Select a location inside the South India service area.", 422)
    issue.lat, issue.lng, issue.public = payload.lat, payload.lng, True
    issue.updated_at = now()
    audit(db, user, "public_pin_updated", issue.id)
    db.commit()
    return details(db, user, issue)


@app.get("/api/public")
def public_issues(db: Db, user: Account, focus: str = ""):
    south, west, north, east = SOUTH_INDIA_BOUNDS
    rows = db.scalars(select(Complaint).where(Complaint.public.is_(True),
        Complaint.lat.between(south, north), Complaint.lng.between(west, east))
        .order_by((Complaint.id == focus).desc(), Complaint.priority.desc()).execution_options(yield_per=150))
    pins = []
    for row in rows:
        if in_south_india(row.lat, row.lng):
            pins.append({"id": row.id, "category": row.category, "status": row.status,
                         "lat": round(row.lat, 2), "lng": round(row.lng, 2)})
            if len(pins) == 150:
                break
    return pins


MIMES = {"image/jpeg", "image/png", "image/webp", "audio/webm", "audio/wav", "audio/x-wav", "audio/mpeg",
         "audio/mp4", "audio/ogg", "audio/flac", "video/webm", "video/mp4"}
FORMAT_EXT = {"audio/webm": ".webm", "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/mpeg": ".mp3",
              "audio/mp4": ".m4a", "audio/ogg": ".ogg", "audio/flac": ".flac"}


def signature(mime, data):
    if mime == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if mime == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if mime == "image/webp":
        return data.startswith(b"RIFF") and data[8:12] == b"WEBP"
    if mime.endswith("webm"):
        return data.startswith(b"\x1a\x45\xdf\xa3")
    if mime.endswith("mp4"):
        return data[4:8] == b"ftyp"
    if mime.endswith("wav"):
        return data.startswith(b"RIFF") and data[8:12] == b"WAVE"
    if mime == "audio/ogg":
        return data.startswith(b"OggS")
    if mime == "audio/flac":
        return data.startswith(b"fLaC")
    return data.startswith(b"ID3") or (len(data) > 1 and data[0] == 255 and data[1] & 224 == 224)


@app.post("/api/media", status_code=201)
async def upload(db: Db, user: Account, file: UploadFile = File()):
    mime = (file.content_type or "").split(";")[0]
    if mime not in MIMES:
        bad("Use a JPEG, PNG, WebP or supported audio file.", 415)
    if mime.startswith("video/"):
        mime = "audio/" + mime.split("/")[1]
    modality = mime.split("/")[0]
    cap = config(db)["image_mb" if modality == "image" else "audio_mb"] * 1024 * 1024
    data = await file.read(cap + 1)
    if not data or len(data) > cap:
        bad("Attachment is empty or exceeds the configured size limit.", 413)
    if not signature(mime, data):
        bad("The file contents do not match the declared media format.", 415)
    name = (file.filename or "attachment").split("/")[-1].split("\\")[-1][:230]
    suffix = FORMAT_EXT.get(mime)
    if suffix and not name.lower().endswith(suffix):
        name += suffix
    item = Media(owner_id=user.id, mime=mime, name=name, size=len(data))
    db.add(item)
    db.flush()
    path = MEDIA_ROOT / item.id
    if SERVERLESS:
        db.add(MediaPayload(media_id=item.id, data=data))
    else:
        path.write_bytes(data)
    try:
        provenance(db, user, modality, "user-provided", modality, {"name": name, "mime": mime, "size": len(data)}, media=item.id)
        db.commit()
    except BaseException:
        if not SERVERLESS:
            path.unlink(missing_ok=True)
        raise
    return {"id": item.id, "name": name, "mime": mime}


@app.get("/api/media/{key}")
def read_media(key: str, db: Db, user: Account):
    row = db.get(Media, key)
    if not row:
        bad("Media not found.", 404)
    if row.owner_id != user.id:
        can_read = False
        for ev in db.scalars(select(Evidence).where(Evidence.media_id == key)):
            permitted = db.scalar(query_queue(db, user).where(Complaint.id == ev.complaint_id))
            if permitted and (user.role == "admin" or ev.kind == "resolution"):
                can_read = True
            if ev.kind == "resolution" and user.role == "citizen":
                invitation = db.scalar(select(Verification).where(
                    Verification.complaint_id == ev.complaint_id, Verification.citizen_id == user.id,
                    Verification.state == "pending", Verification.expires_at > now()))
                if invitation:
                    issue = db.get(Complaint, ev.complaint_id)
                    if issue.status == "AdminVerified" and ev.id in current_resolution(db, issue):
                        can_read = True
                        break
        if not can_read:
            bad("Media not found.", 404)
    if SERVERLESS:
        return Response(media_bytes(row), media_type=row.mime, headers={"Cache-Control": "private, no-store"})
    path = MEDIA_ROOT / row.id
    if not path.is_file():
        bad("Media not found.", 404)
    return FileResponse(path, media_type=row.mime, filename=row.name, content_disposition_type="inline",
                        headers={"Cache-Control": "private, no-store"})


@app.post("/api/media/{media_id}/observe")
async def observe(media_id: str, db: Db, user: Account):
    require(user, "citizen")
    media = media_for(db, user, [media_id], "image/")[0]
    try:
        outcome = await providers.analyse(media)
    except providers.ProviderError:
        return {"ready": False}
    parent = db.scalar(select(Content.id).where(Content.media_id == media.id, Content.kind == "image").limit(1))
    provenance(db, user, "visual_observation", "AI-generated", "image",
               outcome.value | {"source": outcome.metadata}, parent=parent, media=media.id, model=outcome.metadata)
    db.commit()
    return {"ready": True}


@app.get("/api/me/providers")
def active_providers(db: Db, user: Account):
    return {"audio_mb": config(db)["audio_mb"], "routes": {
        cap: [{"provider": name, "model": model} for name, model, key, _ in providers.credentials_for(db, cap)[1] if key]
        for cap in providers.CAPS}}


def validate_speech(value, settings):
    allowed = settings["languages"].split(",")
    detected = (value.get("language") or "").lower()
    unsupported = detected and detected not in allowed and detected not in {SPEECH_LANGUAGES[c] for c in allowed}
    foreign_script = any(ch.isalpha() and not re.match(r"[a-zA-Z\u0600-\u06ff\u0900-\u0d7f]", ch)
                         for ch in value["text"])
    if unsupported or foreign_script or not value["text"].strip():
        bad("I couldn’t identify the language. Choose your language beside the mic and try again.", 422)


@app.post("/api/dictate")
async def dictate(db: Db, user: Account, file: UploadFile = File(), language: str = Form(default="")):
    settings = config(db)
    if language and language not in settings["languages"].split(","):
        bad("Select a supported transcription language.", 422)
    mime = (file.content_type or "").split(";")[0]
    if mime not in FORMAT_EXT:
        bad("Unsupported recording format.", 415)
    limit = settings["audio_mb"] * 1024 * 1024
    data = await file.read(limit + 1)
    if not data or len(data) > limit or not signature(mime, data):
        bad("The recording is empty, invalid or too large.", 422)
    try:
        result = await providers.run("asr", recording=(f"voice{FORMAT_EXT[mime]}", data, mime), language=language)
    except providers.ProviderError:
        bad("Could not transcribe this recording. Check the speech provider or type your message.", 503)
    validate_speech(result.value, settings)
    return {"text": result.value["text"]}


@app.post("/api/transcribe")
async def transcribe(db: Db, user: Account, media_id: str = Form(), language: str = Form(default="")):
    media = media_for(db, user, [media_id], "audio/")[0]
    if language and language not in config(db)["languages"].split(","):
        bad("Select a supported transcription language.", 422)
    try:
        outcome = await providers.run("asr", media=media, language=language)
    except providers.ProviderError as exc:
        if DEMO and exc.category == "configuration_required":
            bad("Whisper is unconfigured. Recording was retained. Type your description or configure an ASR provider.", 503)
        bad("Transcription is temporarily unavailable. Recording was retained.", 503)
    parent = db.scalar(select(Content.id).where(Content.media_id == media.id, Content.kind == "audio").limit(1))
    validate_speech(outcome.value, config(db))
    language = outcome.value["language"] or language or None
    content_id = provenance(db, user, "transcript", "AI-generated", "audio", outcome.value, parent=parent,
                            media=media.id, model=outcome.metadata, language=language)
    db.commit()
    return {**outcome.value, "id": content_id}


def conversation(db, user, lock=False, thread="main"):
    if thread != "main":
        query = select(ChatThread).where(ChatThread.id == thread, ChatThread.owner_id == user.id)
        row = db.scalar(query.with_for_update() if lock else query)
        if not row:
            bad("Chat not found.", 404)
        return row
    query = select(Conversation).where(Conversation.id == user.id)
    row = db.scalar(query.with_for_update() if lock else query)
    return row if row else Conversation(id=user.id, messages=[])


@app.get("/api/chat/threads")
def list_threads(db: Db, user: Account):
    rows = db.execute(select(ChatThread.id, ChatThread.title, ChatThread.updated_at)
                      .where(ChatThread.owner_id == user.id, ChatThread.title != ""))
    items = [{"id": key, "title": title, "at": utc(at).isoformat()} for key, title, at in rows]
    legacy = db.get(Conversation, user.id)
    if legacy and legacy.messages:
        title = next((m["text"] for m in legacy.messages if m["role"] == "user" and m["text"]), "Earlier chat")
        items.append({"id": "main", "title": title[:80], "at": legacy.messages[-1]["at"]})
    return sorted(items, key=lambda item: item["at"], reverse=True)


@app.post("/api/chat/threads", status_code=201)
def new_thread(db: Db, user: Account):
    row = ChatThread(owner_id=user.id, messages=[])
    db.add(row)
    db.commit()
    return {"id": row.id}


def repair_old_preview(db, user, row):
    """Recover pre-validation previews without losing the original report or evidence."""
    preview = row.messages[-1].get("preview") if row.messages else None
    if not preview or preview.get("has_coordinates") or agent.usable_place({"label": preview["location"]}):
        return
    draft = db.get(Draft, preview["id"])
    if not draft or draft.owner_id != user.id or draft.complaint_id:
        return
    data = draft.data
    row.pending = {"waiting": "location", "text": data["description"], "place": None,
                   "media_ids": data["media_ids"], "transcripts": data.get("original_transcripts", []),
                   "decision": data.get("assessment")}
    row.messages = [*row.messages[:-1], {**row.messages[-1], "preview": None, "needs": "location",
                    "text": "Which street or nearby landmark is this on? You can also share your location."}]


@app.get("/api/chat")
def history(db: Db, user: Account, thread: str = "main"):
    row = conversation(db, user, thread=thread)
    repair_old_preview(db, user, row)
    return {"messages": row.messages, "pending": bool(row.pending)}


SUBMIT = re.compile(
    r"(?:(?:yes[, ]+|please |go ahead and )*(?:submit|send|file|approve|confirm)(?: and submit)?"
    r"(?: (?:it|this|that|(?:my |the |this )?(?:complaint|report|request)))?(?: now| please| kar do| karo)?"
    r"|(?:yes|yeah|yep|sure|ok(?:ay)?)(?:,? (?:please|go ahead))?|go ahead|approved|हाँ|हां|जमा कर दो|सबमिट करो|জমা দিন)[.! ]*", re.I)
REPAIR = re.compile(
    r"(?:please )?(?:(?P<first>CV-[A-F0-9]{4,8})[,: ]+)?"
    r"(?P<action>confirm(?: the)? repair|confirm|(?:(?:it|this|the issue|the problem|the repair|the road|the pothole) (?:is |has been |was )|it's )?(?:fixed|resolved|not fixed|still broken|still not fixed|unresolved|not resolved|still unresolved)|dispute|request community verification|ask the community)"
    r"(?: (?:for )?(?P<last>CV-[A-F0-9]{4,8}))?(?:[,:-] +(?P<note>.+))?[.! ]*", re.I)


REPAIR_POSITIVE = re.compile(r"\b(?:fixed|resolved|repaired|sorted out|taken care of)\b", re.I)
REPAIR_UNCERTAIN = re.compile(
    r"\?|\b(?:not|never|isn['’]t|wasn['’]t|hasn['’]t|haven['’]t|aren['’]t|unfixed|unresolved|"
    r"still broken|maybe|might|probably|unsure|seems?|appears?|if|when|until|after|wish|would|could be|should be|needs?|but|however)\b|"
    r"\b(?:do|don['’]t)\s+not\s+close\b|\bdon['’]t\s+close\b", re.I)
REPAIR_CLOSE = re.compile(r"\b(?:close|complete|mark (?:it|this|the complaint) as (?:fixed|resolved))\b", re.I)


def repair_command(text):
    ids = {key.upper() for key in agent.ID_PATTERN.findall(text)}
    direct_close = re.match(r"^(?:please )?close (?:it\b|(?:my|the|this|that) (?:complaint|report)\b|CV-)", text, re.I)
    match = REPAIR.fullmatch(text)
    if not REPAIR_UNCERTAIN.search(text) and (direct_close or (REPAIR_POSITIVE.search(text) and REPAIR_CLOSE.search(text))):
        action, note, description = "confirm", text, text
    elif match and not SUBMIT.fullmatch(text):
        phrase = match["action"].lower()
        action = ("community" if "community" in phrase else
                  "dispute" if phrase.endswith(("not fixed", "still broken", "unresolved", "not resolved", "dispute")) else "confirm")
        if action == "confirm" and REPAIR_UNCERTAIN.search(text):
            return None
        note, description = match["note"] or text, ""
    else:
        return None
    if len(ids) > 1 or (match and match["first"] and match["last"]):
        bad("Please verify one complaint at a time.", 422)
    return action, next(iter(ids), None), note, description


def repair_subjects(text):
    ignored = set("i it is was my about for the an this that issue problem complaint report reported "
                  "fixed resolved repaired sorted out taken care of close complete mark as "
                  "yeah yes thank thanks so now please can you and go ahead has have been were to at near on".split())
    return {word.removesuffix("s") for word in re.findall(r"[^\W_]+", text.casefold()) if word not in ignored}


async def repair_in_chat(db, user, payload, request, convo, command):
    action, key, note, description = command
    own = {row.id: row for row in db.scalars(query_queue(db, user))}
    invites = {v.complaint_id: v.id for v in db.scalars(select(Verification).join(
        Complaint, Complaint.id == Verification.complaint_id).where(
        Verification.citizen_id == user.id, Verification.state == "pending",
        Verification.expires_at > now(), Complaint.status == "AdminVerified"))}
    targets = {row.id for row in own.values() if row.status == "AdminVerified"} | invites.keys()
    if not key and description:
        words = repair_subjects(description)
        location = re.search(r"\b(?:at|near|on) +(.+?)(?=\s+(?:is|was|were|has|have|so|and|please|fixed)\b|[,.!;]|$)", description, re.I)
        named_place = location[1].strip().casefold() if location else None
        scores = {row.id: len(words & repair_subjects(f"{row.title} {row.description} {row.location}"))
                  for row in own.values() if not named_place or named_place in row.location.casefold()}
        if words:
            best = max(scores.values(), default=0)
            matches = [id for id, score in scores.items() if best and score == best]
            if len(matches) == 1:
                key = matches[0]
            elif matches:
                targets &= set(matches)
        elif len(targets) == 1:
            key = next(iter(targets))
    elif not key and len(targets) == 1:
        key = next(iter(targets))
    if not key and action == "confirm" and targets:
        media_for(db, user, payload.media_ids, mime="image/")
        choices = sorted(targets)
        result = {"text": "Which complaint should I close? Reply with one of these IDs: " + ", ".join(choices) + ".",
                  "repair_choices": choices, "items": [agent.slim(issue_json(db, own[id])) for id in choices if id in own]}
        reply = agent.persist_response(db, user, convo, payload.text.strip(), result, payload.media_ids)
        db.commit()
        return reply
    if not key:
        bad("Include the complaint ID. Awaiting verification: " + ", ".join(sorted(targets))
            if targets else "No repairs are awaiting your verification.", 422)
    if key not in targets:
        if action == "confirm" and key in own and own[key].status == "Completed":
            result = {"text": f"{key} is already closed.", "items": [agent.slim(issue_json(db, own[key]))]}
            reply = agent.persist_response(db, user, convo, payload.text.strip(), result)
            db.commit()
            return reply
        bad("That repair is not awaiting your verification.", 409)
    if key in own:
        if action == "community" and payload.media_ids:
            bad("Remove the attachments before requesting community verification.", 422)
        act(key, Action(action=action, approved=True, note=note, media_ids=payload.media_ids),
            request, db, user)
        return convo.messages[-1]
    else:
        if action == "community":
            bad("You already have an invitation to verify this repair.", 422)
        if not payload.media_ids:
            bad("Attach a current photo and send your observation again.", 422)
        receipt = await submit_verification(invites[key], CommunityResponse(
            outcome="fixed" if action == "confirm" else "unresolved", approved=True,
            feedback=note, media_ids=payload.media_ids), request, db, user)
    return {"text": f"{key} · {receipt['status']}"}


@app.post("/api/chat")
async def chat(payload: Chat, request: Request, db: Db, user: Account):
    if not (payload.text.strip() or payload.media_ids or payload.place or payload.text_only or payload.restart):
        bad("Enter a message or add evidence.", 422)
    # Lock the owning user before opening the conversation, including its first turn.
    db.scalar(select(User).where(User.id == user.id).with_for_update())
    thread = request.query_params.get("thread", "main")
    convo = conversation(db, user, lock=True, thread=thread)
    repair_old_preview(db, user, convo)
    text = payload.text.strip()
    citizen = user.role == "citizen"
    if citizen:
        last = convo.messages[-1] if convo.messages and not payload.restart else {}
        choices = last.get("repair_choices", [])
        selected = text.rstrip(".! ").upper()
        if selected in choices and not payload.media_ids:
            payload = payload.model_copy(update={"media_ids": convo.messages[-2].get("media_ids", [])})
        command = ("confirm", selected, text, "") if selected in choices else repair_command(text)
        if command:
            return await repair_in_chat(db, user, payload, request, convo, command)
    result = None
    edit = re.fullmatch(r"(?:please )?(?:edit|update|correct) (?:my |the |this )?(?:complaint|report|preview)?\s*"
                        r"(?P<key>CV-[A-F0-9]{4,8})?[.! ]*", text, re.I)
    if citizen and edit and not (payload.media_ids or payload.place):
        recent = convo.messages[-1] if convo.messages and not payload.restart else {}
        if edit["key"]:
            issue = get_issue(db, user, edit["key"])
            if can_edit_complaint(db, user, issue):
                result = {"text": f"Edit the description or location of {issue.id}.",
                          "action": {"label": "Edit complaint", "issue": issue.id, "edit": True}}
            else:
                result = {"text": "This complaint can only be edited before work starts and before other reports are linked."}
        elif recent.get("preview"):
            result = {"text": "Edit your complaint preview before submitting.", "preview": recent["preview"]}
        else:
            result = {"text": "Include the complaint ID, for example “edit complaint CV-1234ABCD”."}
    awaiting_tool = bool(convo.messages and not payload.restart and convo.messages[-1].get("tool_approval")
                         and SUBMIT.fullmatch(text) and not (payload.place or payload.media_ids))
    if user.role == "admin" and not payload.restart and not awaiting_tool:
        result = await admin_chat.handle(db, user, convo, payload, request, check_repair_photo, apply_action, SUBMIT)
    if result is not None:
        pass
    elif citizen and not awaiting_tool and SUBMIT.fullmatch(text) and not (payload.place or payload.media_ids):
        waiting = (convo.pending or {}).get("waiting")
        last = convo.messages[-1] if convo.messages and not payload.restart else {}
        preview = last.get("preview")
        if preview and not waiting:
            return submit_preview(Approval(draft_id=preview["id"], approved=True, public=payload.public, pin=payload.pin),
                           db, user, text, thread)
        guidance = {"location": "Which street or landmark is this near?",
                    "description": "What issue should I report?",
                    "consistency": "Send a replacement photo or say ‘continue with text only’."}
        if last.get("submitted"):
            result = {"text": last["text"], "submitted": last["submitted"]}
        elif waiting:
            result = {"text": guidance[waiting], "needs": waiting}
        else:
            result = {"text": "What should I report, and where did it happen?"}
    elif citizen and not payload.restart and re.fullmatch(r"(?:see|use|show)(?: me)? (?:my |the )?(?:above|previous|last) (?:problem|report|complaint|preview)[.! ]*", text, re.I):
        result = {"text": "What issue should I report?"}
        for row in reversed(convo.messages):
            if row.get("submitted") or row.get("preview") or row.get("needs"):
                result = {k: row[k] for k in ("text", "preview", "needs", "submitted", "items") if k in row}
                break
            if row.get("restart"):
                break
    elif payload.restart and not payload.text.strip() and not payload.media_ids and not payload.place:
        convo.pending = None
        result = {"text": "Tell me about the new issue whenever you’re ready."}
    else:
        tool_handlers = {
            "request": request,
            "check_repair_photo": check_repair_photo,
            "apply_action": apply_action,
            "submit_verification": submit_verification,
            "unchecked_repair": unchecked_repair,
            "comparison_media": comparison_media,
            "submit_pattern": SUBMIT,
        }
        state = await agent.create_graph(db, user, convo, tool_handlers=tool_handlers).ainvoke(
            {"request": payload}, {"recursion_limit": 24})
        convo.pending = state.get("pending")
        result = state["result"]
    reply = agent.persist_response(db, user, convo, payload.text.strip(), result, payload.media_ids, restart=payload.restart)
    db.commit()
    return reply


@app.put("/api/chat/drafts/{key}")
async def edit_chat_draft(key: str, payload: ComplaintEdit, db: Db, user: Account, thread: str = "main"):
    require(user, "citizen")
    db.scalar(select(User).where(User.id == user.id).with_for_update())
    convo = conversation(db, user, True, thread)
    draft = db.get(Draft, key)
    if not draft or draft.owner_id != user.id or draft.data.get("thread", "main") != thread:
        bad("This preview is unavailable.", 404)
    latest = convo.messages[-1].get("preview") if convo.messages else None
    if draft.complaint_id or draft.data.get("superseded") or not latest or latest["id"] != key:
        bad("Open the latest complaint preview to edit it.", 409)
    data = draft.data
    place = {"label": payload.location, "lat": None, "lng": None}
    if payload.location == data["location"]:
        place.update(lat=data.get("lat"), lng=data.get("lng"))
    if not agent.usable_place(place):
        bad("Enter a specific street or nearby landmark.", 422)
    request = Chat(text=payload.description, place=place, media_ids=data["media_ids"])
    state = await agent.create_graph(db, user, convo).ainvoke(
        {"request": request, "editing_draft": True}, {"recursion_limit": 24})
    result = state["result"]
    draft.data = {**data, "superseded": True}
    convo.pending = state.get("pending")
    reply = agent.persist_response(db, user, convo, "Edit complaint preview", result)
    db.commit()
    return reply


@app.put("/api/chat/complaints/{key}")
def edit_filed_complaint(key: str, payload: FiledComplaintEdit, db: Db, user: Account, thread: str = "main"):
    require(user, "citizen")
    db.scalar(select(User).where(User.id == user.id).with_for_update())
    convo = conversation(db, user, True, thread)
    issue = get_issue(db, user, key, True)
    if not can_edit_complaint(db, user, issue):
        bad("Only the original reporter can edit an unshared complaint before work starts.", 409)
    if utc(issue.updated_at) != utc(payload.expected_updated_at):
        bad("This complaint changed. Reopen it to review the latest details before editing.", 409)
    changed_location = payload.location != issue.location
    if changed_location and issue.public:
        bad("Use Update public map pin to change a published location.", 422)
    if changed_location and not agent.usable_place({"label": payload.location}):
        bad("Enter a specific street or nearby landmark.", 422)
    if payload.description == issue.description and not changed_location:
        bad("Change the description or location before saving.", 422)
    previous = {"title": issue.title, "description": issue.description, "location": issue.location,
                "lat": issue.lat, "lng": issue.lng}
    issue.description = payload.description
    issue.title = payload.description.splitlines()[0][:86]
    if changed_location:
        issue.location = payload.location
        issue.lat = issue.lng = None
    issue.updated_at = now()
    db.add(Timeline(complaint_id=issue.id, actor_id=user.id, previous=issue.status, status=issue.status,
                    reason="The reporter corrected the complaint details."))
    audit(db, user, "complaint_edited", issue.id, previous=previous,
          description=issue.description, location=issue.location)
    notify_department(db, issue, f"The reporter updated {issue.id}. Review the complaint details.",
                      f"edit:{issue.id}:{issue.updated_at.isoformat()}")
    result = {"text": f"Complaint {issue.id} was updated.", "items": [agent.slim(issue_json(db, issue))]}
    reply = agent.persist_response(db, user, convo, f"Edit complaint {issue.id}", result)
    db.commit()
    return reply


@app.post("/api/chat/approve")
def approve(payload: Approval, db: Db, user: Account, thread: str = "main"):
    return submit_preview(payload, db, user, "Approve complaint", thread)


def submit_preview(payload, db, user, label, thread):
    require(user, "citizen")
    db.scalar(select(User).where(User.id == user.id).with_for_update())
    draft = db.get(Draft, payload.draft_id)
    if not draft or draft.owner_id != user.id:
        bad("This preview is unavailable.", 404)
    convo = conversation(db, user, True, thread)
    if draft.data.get("thread", "main") != thread:
        bad("This preview belongs to another chat.", 409)
    replay = bool(draft.complaint_id)
    if draft.data.get("superseded") and not replay:
        bad("This preview was replaced. Use the latest preview to submit.", 409)
    if payload.place and not replay:
        draft.data = {**draft.data, "location": payload.place.label, "lat": payload.place.lat, "lng": payload.place.lng}
    if not agent.usable_place({"label": draft.data["location"], "lat": draft.data.get("lat"),
                               "lng": draft.data.get("lng")}) and not draft.complaint_id:
        bad("Please add a street name or nearby landmark first.", 422)
    if not replay:
        data = {**draft.data, "public": payload.public}
        if payload.pin:
            if not payload.public or not in_south_india(payload.pin.lat, payload.pin.lng):
                bad("Select a public pin inside the South India service area.", 422)
            data.update(lat=payload.pin.lat, lng=payload.pin.lng)
        if payload.public and (data.get("lat") is None or data.get("lng") is None or
                               not in_south_india(data["lat"], data["lng"])):
            bad("Choose a map pin in South India, or turn off public sharing and submit privately.", 422)
        draft.data = data
        approval.resume(db, "intake", draft.id, "submit")
    issue, linked = submit_draft(db, user, draft.id)
    text = (f"Your report was linked to {issue.id}. Your evidence was saved and the issue’s priority was reviewed."
            if linked else f"Complaint {issue.id} was submitted to {DEPARTMENTS[issue.department_id]}.")
    result = {"text": text, "items": [agent.slim(issue_json(db, issue))], "submitted": draft.id}
    reply = agent.persist_response(db, user, convo, label, result) if not replay else result
    db.commit()
    return reply


def existing_operation(db, user, request, payload):
    value = request.headers.get("Idempotency-Key")
    if not value and request.url.path == "/api/chat":
        value = str(uuid4())
    if value is None:
        bad("An Idempotency-Key header is required.", 422)
    try:
        value = str(UUID(value))
    except ValueError:
        bad("Use a UUID idempotency key.", 422)
    digest = hashlib.sha256((request.url.path + payload.model_dump_json()).encode()).hexdigest()
    db.scalar(select(User).where(User.id == user.id).with_for_update())
    row = db.get(Operation, (user.id, value))
    if row and row.fingerprint != digest:
        bad("This request key was used for a different action.", 409)
    return value, digest, row


@app.post("/api/complaints/{key}/actions")
def act(key: str, payload: Action, request: Request, db: Db, user: Account):
    result = apply_action(key, payload, request, db, user)
    db.commit()
    return result


def apply_action(key, payload, request, db, user):
    op, digest, previous = existing_operation(db, user, request, payload)
    if previous:
        return previous.result
    issue = get_issue(db, user, key, True)
    action, note = payload.action, payload.note.strip()
    media = media_for(db, user, payload.media_ids)
    if action in {"start", "resolve", "escalate"}:
        require(user, "admin")
        if action == "start":
            if issue.status != "NotResolved":
                bad("Only unresolved complaints can start work.", 409)
            transition(db, user, issue, "WorkInProgress", "The department started work.")
        elif action == "resolve":
            if issue.status not in {"NotResolved", "WorkInProgress"}:
                bad("This complaint is already awaiting verification or completed.", 409)
            if not note or not any(m.mime.startswith("image/") for m in media):
                bad("Add a resolution summary and after-photo.", 422)
            before, _ = comparison_media(db, issue)
            for image in media:
                if not image.mime.startswith("image/"):
                    bad("Choose only photos for repair evidence.", 422)
                if before:
                    digest = repair_digest(issue, before, image)
                    check = db.get(Operation, (user.id, "vlm:" + digest[:32]))
                    if not check or check.fingerprint != digest or not check.result.get("passed"):
                        bad("Check each after-photo against the original before submitting.", 409)
            issue.resolution = note
            evidence = attach(db, issue, media, "resolution")
            transition(db, user, issue, "AdminVerified", "The department submitted resolution evidence.", evidence)
            approval.start(db, "resolution", str(resolution_event(db, issue).id))
            audit(db, user, "resolution_submitted", issue.id, evidence=evidence)
        else:
            if not note or issue.status not in {"NotResolved", "WorkInProgress"}:
                bad("Provide a reason and select an active complaint.", 422)
            old = issue.priority
            issue.priority = min(100, old + 10)
            issue.priority_reasons = [*issue.priority_reasons, {"label": "Department escalation", "points": issue.priority - old}]
            audit(db, user, "admin_override", issue.id, previous=old, updated=issue.priority, reason=note)
            transition(db, user, issue, issue.status, "The department escalated this complaint.")
    else:
        require(user, "citizen")
        if action == "evidence":
            if not media:
                bad("Attach supporting evidence.", 422)
            refs = attach(db, issue, media, "follow_up")
            audit(db, user, "additional_evidence", issue.id, evidence=refs, note=note)
            notify_department(db, issue, f"Additional evidence was attached to {issue.id}.", f"evidence:{refs[0]}")
        else:
            if issue.status != "AdminVerified":
                bad("This complaint is not awaiting verification.", 409)
            if action == "confirm":
                if any(not item.mime.startswith("image/") for item in media):
                    bad("Use photos as supporting evidence for a repair confirmation.", 422)
                refs = attach(db, issue, media, "confirmation")
                approval.resume(db, "resolution", str(resolution_event(db, issue).id), "confirm")
                transition(db, user, issue, "Completed", "A reporter confirmed the repair.", refs)
                audit(db, user, "citizen_confirmed", issue.id, evidence=refs)
            elif action == "dispute":
                if not note:
                    bad("Describe what still needs repair.", 422)
                refs = attach(db, issue, media, "dispute")
                approval.resume(db, "resolution", str(resolution_event(db, issue).id), "dispute")
                transition(db, user, issue, "NotResolved", "A reporter disputed the repair.", refs)
                audit(db, user, "citizen_disputed", issue.id, reason=note, evidence=refs)
                notify_department(db, issue, f"{issue.id} was reopened after a dispute.", f"dispute:{op}")
            else:
                request_community(db, user, issue)
    result = {"complaint_id": issue.id, "status": issue.status, "verification_state": issue.verification_state}
    audit(db, user, action, issue.id, **result)
    if user.role == "citizen" and not getattr(request, "is_tool_call", False):
        reply = {"text": f"{issue.id} · " + {
            "confirm": "Repair confirmed. The complaint is closed (Completed).", "dispute": "Dispute recorded. The issue was reopened.",
            "community": "Nearby opted-in citizens were invited to verify the repair.", "evidence": "Evidence was added."
        }[action], "items": [agent.slim(issue_json(db, issue))]}
        if action == "confirm" and media:
            reply["text"] += " Your supporting photos were saved."
        agent.persist_response(db, user, conversation(db, user, True, request.query_params.get("thread", "main")),
                               payload.note if request.url.path == "/api/chat" else action.capitalize(), reply, payload.media_ids)
    db.add(Operation(user_id=user.id, id=op, fingerprint=digest, result=result))
    return result


def repair_digest(issue, before, after):
    return hashlib.sha256(f"repair:{issue.id}:{before.id}:{after.id}".encode()).hexdigest()


def unchecked_repair(db, issue):
    if issue.status != "AdminVerified":
        return None
    event = resolution_event(db, issue)
    if not event or event.previous not in {"NotResolved", "WorkInProgress"}:
        return None
    before, after = comparison_media(db, issue)
    if not before or not after or not event.actor_id:
        return None
    for ref in event.evidence_ids:
        evidence = db.get(Evidence, ref)
        if not evidence or evidence.kind != "resolution":
            continue
        photo = db.get(Media, evidence.media_id)
        if not photo.mime.startswith("image/"):
            continue
        digest = repair_digest(issue, before, photo)
        saved = db.get(Operation, (event.actor_id, "vlm:" + digest[:32]))
        if not saved or saved.fingerprint != digest or not saved.result.get("passed"):
            return event
    return None


@app.post("/api/complaints/{key}/return-repair/{event_id}")
def return_repair(key: str, event_id: int, db: Db, user: Account):
    require(user, "admin")
    issue = get_issue(db, user, key, True)
    event = unchecked_repair(db, issue)
    if not event or event.id != event_id:
        bad("This repair is no longer eligible for return. Refresh the complaint.", 409)
    approval.resume(db, "resolution", str(event.id), "dispute")
    audit(db, user, "unchecked_repair_returned", issue.id, event_id=event.id,
          summary=issue.resolution, evidence=event.evidence_ids)
    issue.resolution = None
    transition(db, user, issue, event.previous,
               "The department reopened this complaint because the repair photos did not have a verified match.")
    db.commit()
    return {"status": issue.status}


@app.post("/api/complaints/{key}/repair-check/{media_id}")
async def repair_check(key: str, media_id: str, db: Db, user: Account):
    result = await check_repair_photo(key, media_id, db, user)
    db.commit()
    return result


async def check_repair_photo(key, media_id, db, user):
    require(user, "admin")
    issue = get_issue(db, user, key)
    if issue.status not in {"NotResolved", "WorkInProgress"}:
        bad("This complaint is no longer open for repair.", 409)
    after, = media_for(db, user, [media_id], "image/")
    before, _ = comparison_media(db, issue)
    if not before:
        return {"manual": True, "passed": False, "message": "No original photo is available. Review the repair photo yourself."}
    digest = repair_digest(issue, before, after)
    receipt = "vlm:" + digest[:32]
    saved = db.get(Operation, (user.id, receipt))
    if saved:
        return saved.result
    if media_bytes(before) == media_bytes(after):
        return {"passed": False, "message": "This is the original photo. Choose a new photo of the completed repair."}
    assessment = await providers.compare(before, after)
    passed = assessment["comparison"] == "resolved" and assessment["confidence"] >= 0.75
    reason = next(iter(assessment["observations"] or assessment["limitations"]), "")
    result = {"passed": passed, "message": reason, "comparison": assessment["comparison"]}
    if passed:
        try:
            with db.begin_nested():
                db.add(Operation(user_id=user.id, id=receipt, fingerprint=digest, result=result))
        except IntegrityError:
            if not db.get(Operation, (user.id, receipt)):
                raise
    return result


@app.get("/api/complaints/{key}/comparison")
async def image_comparison(key: str, db: Db, user: Account):
    issue = get_issue(db, user, key)
    before, after = comparison_media(db, issue)
    if before and user.role == "citizen" and before.owner_id != user.id:
        before = None
    return await providers.compare(before, after)


def comparison_media(db, issue):
    images = db.scalars(select(Evidence).where(Evidence.complaint_id == issue.id).order_by(Evidence.created_at)).all()
    resolution = set(current_resolution(db, issue))
    before = after = None
    for evidence in images:
        media = db.get(Media, evidence.media_id)
        if media.mime.startswith("image/"):
            if evidence.kind == "original" and before is None:
                before = media
            elif evidence.id in resolution:
                after = media
    return before, after


@app.get("/api/verification")
def verifications(db: Db, user: Account):
    query = select(Verification)
    if user.role == "citizen":
        query = query.where(Verification.citizen_id == user.id)
    else:
        query = query.where(Verification.complaint_id.in_(query_queue(db, user).with_only_columns(Complaint.id)))
    result = []
    for row in db.scalars(query.order_by(Verification.created_at.desc())):
        issue = db.get(Complaint, row.complaint_id)
        state = "expired" if row.state == "pending" and utc(row.expires_at) <= now() else row.state
        # Share department repair photos only during the assigned verification window.
        event = resolution_event(db, issue) if issue.status == "AdminVerified" else None
        photos = []
        if event and state == "pending" and row.citizen_id == user.id:
            photos = list(db.scalars(select(Evidence.media_id).join(Media, Media.id == Evidence.media_id).where(
                Evidence.complaint_id == issue.id, Evidence.kind == "resolution",
                Evidence.id.in_(event.evidence_ids), Media.mime.startswith("image/"))))
        result.append({"department": DEPARTMENTS[issue.department_id], "photos": photos,
                       "repair_at": event.created_at if event else None,
                       "id": row.id, "complaint_id": issue.id, "category": issue.category, "state": state,
                       "expires_at": row.expires_at, "lat": round(issue.lat, 2) if issue.lat is not None else None,
                       "lng": round(issue.lng, 2) if issue.lng is not None else None,
                       "assessment": row.assessment if user.role == "admin" or row.citizen_id == user.id else None})
    return result


@app.post("/api/verification/{key}")
async def submit_verification(key: str, payload: CommunityResponse, request: Request, db: Db, user: Account):
    require(user, "citizen")
    op, digest, previous = existing_operation(db, user, request, payload)
    if previous:
        return previous.result
    invitation = db.get(Verification, key)
    if not invitation or invitation.citizen_id != user.id:
        bad("Verification invitation not found.", 404)
    issue = db.scalar(select(Complaint).where(Complaint.id == invitation.complaint_id).with_for_update())
    db.refresh(invitation)
    if invitation.state != "pending" or utc(invitation.expires_at) <= now() or issue.status != "AdminVerified":
        bad("This verification invitation is no longer active.", 409)
    media = media_for(db, user, payload.media_ids, "image/")
    before, after = comparison_media(db, issue)
    assessment = await providers.compare(before, after)
    field_assessment = await providers.compare(after, media[0]) if after else None
    invitation.assessment = {"before_after": assessment, "repair_and_field_observation": field_assessment}
    invitation.feedback = payload.feedback
    invitation.state = payload.outcome
    refs = attach(db, issue, media, "community")
    status = "Completed" if payload.outcome == "fixed" else "NotResolved"
    approval.resume(db, "resolution", str(resolution_event(db, issue).id), "confirm" if status == "Completed" else "dispute")
    transition(db, user, issue, status, "A community verifier reported the repair was confirmed." if status == "Completed"
               else "A community verifier reported that the issue remains.", refs)
    audit(db, user, "community_response", issue.id, invitation=key, outcome=payload.outcome, evidence=refs)
    result = {"complaint_id": issue.id, "status": status, "assessment": invitation.assessment}
    if not getattr(request, "is_tool_call", False):
        agent.persist_response(db, user, conversation(db, user, True, request.query_params.get("thread", "main")), payload.feedback if request.url.path == "/api/chat" else "Send verification",
            {"text": f"Your community observation for {issue.id} was recorded."})
    db.add(Operation(user_id=user.id, id=op, fingerprint=digest, result=result))
    if not getattr(request, "is_tool_call", False):
        db.commit()
    return result


@app.get("/api/preferences")
def preferences(db: Db, user: Account):
    require(user, "citizen")
    row = db.get(Preference, user.id)
    return {key: getattr(row, key) for key in ("verify", "nearby", "lat", "lng")} if row else None


@app.put("/api/preferences")
def save_preferences(payload: Preferences, db: Db, user: Account):
    require(user, "citizen")
    if not payload.verify and not payload.nearby:
        row = db.get(Preference, user.id)
        if row:
            db.delete(row)
        db.commit()
        return {"ok": True}
    if payload.lat is None or payload.lng is None:
        bad("Provide both coordinates for nearby updates.", 422)
    db.merge(Preference(user_id=user.id, **(payload.model_dump() | {"lat": round(payload.lat, 2), "lng": round(payload.lng, 2)})))
    db.commit()
    return {"ok": True}


@app.get("/api/notifications")
def notifications(db: Db, user: Account, page: int | None = Query(None, ge=1)):
    query = select(Notification).where(Notification.user_id == user.id)
    ordered = query.order_by(Notification.created_at.desc(), Notification.id)
    rows = db.scalars(ordered.limit(100) if page is None else ordered.limit(25).offset((page - 1) * 25))
    items = []
    for row in rows:
        kind, _, ref = row.dedupe.partition(":")
        target = "map" if kind == "nearby" else "verification" if kind in {"verify", "reminder"} else "complaint"
        items.append({"id": row.id, "message": row.message, "read": row.read, "at": row.created_at,
                      "complaint_id": row.complaint_id, "target": target,
                      "invitation": ref if target == "verification" else None,
                      "delivery": "simulated" if DEMO else "in-app"})
    if page is None:
        return items
    counts = select(func.count()).select_from(Notification).where(Notification.user_id == user.id)
    return {"items": items, "total": db.scalar(counts),
            "unread": db.scalar(counts.where(Notification.read.is_(False)))}


@app.post("/api/notifications/read")
def read_notifications(db: Db, user: Account):
    for row in db.scalars(select(Notification).where(Notification.user_id == user.id, Notification.read.is_(False))):
        row.read = True
    db.commit()
    return {"ok": True}


@app.get("/api/me/chat-models")
def chat_models(db: Db, user: Account):
    pref = db.get(ProviderSetting, providers.personal_id(user.id, "chat"))
    return {"options": providers.chat_options(db, user.id), "models": pref.data["models"] if pref else []}


@app.put("/api/me/chat-models")
def save_chat_models(models: list[str], db: Db, user: Account):
    allowed = {f"{provider}:{model}" for provider, names in providers.chat_options(db, user.id).items()
               for model in names}
    if len(models) > 2 or len(set(models)) != len(models) or not set(models) <= allowed:
        bad("Choose different chat models with available keys.", 422)
    pref = providers.personal_id(user.id, "chat")
    if models:
        db.merge(ProviderSetting(id=pref, data={"models": models}))
    elif row := db.get(ProviderSetting, pref):
        db.delete(row)
    db.commit()
    return chat_models(db, user)


@app.get("/api/me/keys")
def personal_keys(db: Db, user: Account):
    return {name: bool(db.get(ProviderSetting, providers.personal_id(user.id, name)))
            for name in providers.PROVIDERS}


@app.put("/api/me/keys")
def update_personal_keys(payload: dict[str, Credential | None], request: Request, db: Db, user: Account):
    # The local demo is bound to loopback. Never accept remote plaintext writes.
    local_demo = (DEMO and request.client and request.client.host in {"127.0.0.1", "::1"}
                  and request.url.hostname in {"localhost", "127.0.0.1", "::1"}
                  and request.headers.get("origin") == f"http://{request.url.netloc}")
    if request.url.scheme != "https" and not local_demo:
        bad("Use HTTPS to save personal keys.", 403)
    if not payload or not payload.keys() <= providers.PROVIDERS.keys():
        bad("Choose a supported provider.", 422)
    for name, credential in payload.items():
        key_id = providers.personal_id(user.id, name)
        if credential is None:
            row = db.get(ProviderSetting, key_id)
            if row:
                db.delete(row)
                pref = db.get(ProviderSetting, providers.personal_id(user.id, "chat"))
                if pref and any(m.startswith(name + ":") for m in pref.data["models"]):
                    db.delete(pref)
        else:
            encrypted = providers.cipher().encrypt(credential.key.encode()).decode()
            db.merge(ProviderSetting(id=key_id, secret=encrypted))
    db.commit()
    return personal_keys(db, user)


@app.get("/api/developer")
def developer_settings(db: Db, user: Developer):
    health = db.scalars(select(Audit).where(Audit.action.in_(("ai_call", "ai_fallback")))
                       .order_by(Audit.id.desc()).limit(50))
    return {"general": config(db), "models": providers.MODELS, "capabilities": providers.CAPS,
            "routes": {cap: providers.route(db, cap).model_dump() for cap in providers.CAPS},
            "credentials": {p: {"configured": bool((row := db.get(ProviderSetting, f"key:{p}")) and row.secret or os.getenv(env)),
                                "stored": bool(row and row.secret), "base_url": url}
                            for p, (url, env) in providers.PROVIDERS.items()},
            "health": [{"capability": r.resource, "at": r.at, **r.details} for r in health]}


@app.put("/api/developer/general")
def update_general(payload: Settings, db: Db, user: Developer):
    db.merge(ProviderSetting(id="general", data=payload.model_dump()))
    audit(db, user, "settings_updated", "general", fields=list(payload.model_dump()))
    db.commit()
    return {"ok": True}


@app.put("/api/developer/routes/{cap}")
def update_route(cap: str, payload: providers.Routing, db: Db, user: Developer):
    if cap not in providers.CAPS:
        bad("Unknown capability.", 404)
    providers.validate_route(cap, payload)
    db.merge(ProviderSetting(id=f"route:{cap}", data=payload.model_dump()))
    audit(db, user, "settings_updated", cap, provider=payload.provider, model=payload.model)
    db.commit()
    return {"ok": True}


def check_provider(provider):
    if provider not in providers.PROVIDERS:
        bad("Unknown provider.", 404)


@app.put("/api/developer/credentials/{provider}")
def save_secret(provider: str, payload: Credential, request: Request, db: Db, user: Developer):
    check_provider(provider)
    if request.url.scheme != "https":
        bad("Credential changes require an HTTPS connection.", 403)
    secret = providers.cipher().encrypt(payload.key.encode()).decode()
    db.merge(ProviderSetting(id=f"key:{provider}", secret=secret))
    audit(db, user, "settings_updated", provider, operation="replace_key")
    db.commit()
    return {"configured": True, "masked": "••••••••"}


@app.delete("/api/developer/credentials/{provider}")
def delete_secret(provider: str, db: Db, user: Developer):
    check_provider(provider)
    row = db.get(ProviderSetting, f"key:{provider}")
    if row:
        db.delete(row)
        audit(db, user, "settings_updated", provider, operation="remove_key")
    db.commit()
    return {"ok": True}


@app.post("/api/developer/test/{provider}")
async def test_provider(provider: str, db: Db, user: Developer):
    check_provider(provider)
    key, url = providers.key_and_url(db, provider)
    return await check_connection(provider, key, url, db, user)


@app.post("/api/me/keys/{provider}/test")
async def test_personal_key(provider: str, db: Db, user: Account):
    check_provider(provider)
    row = db.get(ProviderSetting, providers.personal_id(user.id, provider))
    if not row or not row.secret:
        bad("Save the key before testing.", 409)
    key = providers.cipher().decrypt(row.secret.encode()).decode()
    return await check_connection(provider, key, providers.PROVIDERS[provider][0], db, user)


async def check_connection(provider, key, url, db, user):
    if not key:
        bad("Configure a provider key first.", 409)
    try:
        if provider == "typesafe":
            result = await providers.request(url + "/systemone", key, 15, body={
                "model": "jev-latest", "state": "A fictional pothole report.",
                "questions": {"civic": {"type": "noul", "instructions": "Is this a civic report?"}},
            })
            if "noul" not in result.get("answers", {}).get("civic", {}):
                raise providers.ProviderError("invalid_response")
            available = ["jev-latest"]
        elif provider == "jev":
            result = await providers.request(url + "/decisions", key, 15, body={
                "model": providers.route(db, "jev").model, "input": "A fictional pothole report.",
                "questions": [{"type": "predicate", "name": "civic", "instructions": "Is this a civic report?"}],
            })
            if not result.get("answers"):
                raise providers.ProviderError("invalid_response")
            available = [result.get("model", providers.route(db, "jev").model)]
        elif provider == "openrouter":
            await providers.request(url + "/key", key, 15)
            available = []
        else:
            result = await providers.request(url + "/models", key, 15)
            available = [m["id"] for m in result.get("data", []) if "id" in m]
    except providers.ProviderError as exc:
        bad(f"Provider connection failed ({exc.category}).", 502)
    audit(db, user, "provider_test", provider, models=len(available))
    db.commit()
    return {"connected": True, "models": available, "verified": [m for m in available if m in providers.MODELS[provider]]}


DIST = ROOT / "frontend/dist"


@app.get("/{path:path}", include_in_schema=False)
def frontend(path: str):
    if path == "api" or path.startswith("api/"):
        bad("API route not found.", 404)
    if not DIST.is_dir():
        bad("Build the frontend or use the Vite development server.", 503)
    candidate = (DIST / path).resolve()
    if candidate.is_relative_to(DIST) and candidate.is_file():
        return FileResponse(candidate)
    return FileResponse(DIST / "index.html")
