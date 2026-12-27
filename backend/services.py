import math
import os
import re
import secrets
from datetime import timedelta
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import func, select, text

from .db import (
    ROOT, SERVERLESS, MediaPayload, Session, Audit, Complaint, Content, Draft, Evidence, Link, Media, Membership,
    Notification, Preference, ProviderSetting, Report, Reporter, Timeline,
    Verification, engine, now,
)

DEPARTMENTS = {
    "roads": "Roads & Infrastructure",
    "sanitation": "Sanitation",
    "drainage": "Water & Drainage",
    "lighting": "Street Lighting",
    "parks": "Parks & Green Spaces",
}
DEFAULTS = {
    "consistency": .68, "priority_threshold": 75, "verification_km": 3,
    "verification_hours": 72, "sla_hours": 72, "image_mb": 5, "audio_mb": 15,
    "languages": "en,hi,ta,te,kn,bn,ml,mr,gu,pa,ur",
}
MEDIA_ROOT = ROOT / os.getenv("MEDIA_DIRECTORY", "var/media")
TERM = re.compile(r"[a-z]{3,}", re.I)
STOP = set("there are the near this that have with from please report issue road street around and for has was still".split())


def bad(message, code=400):
    raise HTTPException(code, message)


SPEECH_LANGUAGES = {"en": "english", "hi": "hindi", "bn": "bengali", "ta": "tamil", "te": "telugu",
                    "kn": "kannada", "ml": "malayalam", "mr": "marathi", "gu": "gujarati",
                    "pa": "punjabi", "ur": "urdu", "as": "assamese", "sa": "sanskrit", "ne": "nepali",
                    "sd": "sindhi", "or": "odia"}


def media_bytes(media):
    if not SERVERLESS:
        return (MEDIA_ROOT / media.id).read_bytes()
    with Session() as db:
        payload = db.get(MediaPayload, media.id)
        if not payload:
            bad("Media not found.", 404)
        return payload.data


def config(db):
    row = db.get(ProviderSetting, "general")
    settings = DEFAULTS | (row.data if row else {})
    settings["languages"] = ",".join(code for code in settings["languages"].split(",") if code in SPEECH_LANGUAGES) or DEFAULTS["languages"]
    if SERVERLESS:
        for cap in ("audio_mb", "image_mb"):
            settings[cap] = min(settings[cap], 4)
    return settings


def draft_media_retention_hours():
    try:
        value = int(os.getenv("DRAFT_MEDIA_RETENTION_HOURS", "72"))
    except ValueError:
        value = 72
    return max(1, value)


def require(user, role):
    if user.role != role:
        bad("This action is unavailable for your account.", 403)


def scope(db, user):
    return select(Membership.department_id).where(Membership.user_id == user.id)


def reporter(db, user, complaint):
    return db.get(Reporter, (complaint.id, user.id)) is not None


def query_queue(db, user):
    if user.role == "admin":
        return select(Complaint).where(Complaint.department_id.in_(scope(db, user)))
    return select(Complaint).where(Complaint.id.in_(
        select(Reporter.complaint_id).where(Reporter.user_id == user.id)
    ))


def get_issue(db, user, key, write=False):
    query = query_queue(db, user).where(Complaint.id == key.upper())
    row = db.scalar(query.with_for_update() if write else query)
    if not row:
        bad("Complaint not found.", 404)
    return row


def take_intake_lock(db):
    if engine.dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(310781)"))


def audit(db, actor, action, resource, **details):
    db.add(Audit(actor_id=actor.id if actor else None, action=action, resource=resource, details=details))


def provenance(db, user, kind, origin, modality, data, parent=None, media=None, model=None, language=None):
    row = Content(owner_id=user.id, parent_id=parent, media_id=media, kind=kind, origin=origin,
                  modality=modality, data=data, language=language,
                  transformations=[{"type": kind, **model}] if model else [])
    db.add(row)
    db.flush()
    return row.id


def media_for(db, user, ids, mime=None):
    if len(ids) > 8:
        bad("Attach up to eight evidence files.")
    rows = []
    for key in dict.fromkeys(ids):
        row = db.get(Media, key)
        if not row or row.owner_id != user.id or (mime and not row.mime.startswith(mime)):
            bad("An attachment is unavailable or has the wrong file type.", 422)
        rows.append(row)
    return rows


def attach(db, complaint, media, kind, report=None):
    ids = []
    for item in media:
        row = db.scalar(select(Evidence).where(
            Evidence.complaint_id == complaint.id, Evidence.media_id == item.id, Evidence.kind == kind))
        if not row:
            row = Evidence(complaint_id=complaint.id, media_id=item.id, kind=kind, report_id=report)
            db.add(row)
            db.flush()
        ids.append(row.id)
    return ids


def notify(db, uid, complaint, message, key):
    existing = db.scalar(select(Notification.id).where(Notification.user_id == uid, Notification.dedupe == key))
    if not existing:
        db.add(Notification(user_id=uid, complaint_id=complaint.id, message=message, dedupe=key))


def notify_reporters(db, complaint, message, key):
    for uid in db.scalars(select(Reporter.user_id).where(Reporter.complaint_id == complaint.id)):
        notify(db, uid, complaint, message, key)


def notify_department(db, complaint, message, key):
    for uid in db.scalars(select(Membership.user_id).where(Membership.department_id == complaint.department_id)):
        notify(db, uid, complaint, message, key)


def transition(db, user, issue, status, reason, evidence=()):
    previous = issue.status
    issue.status = status
    issue.updated_at = now()
    issue.verification_state = {"AdminVerified": "awaiting_citizen", "Completed": "accepted"}.get(status, "none")
    entry = Timeline(complaint_id=issue.id, actor_id=user.id if user else None,
                     previous=previous, status=status, reason=reason, evidence_ids=list(evidence))
    db.add(entry)
    db.flush()
    audit(db, user, "status_transition", issue.id, previous=previous, status=status,
          reason=reason, evidence=list(evidence))
    notify_reporters(db, issue, f"{issue.id} · {reason}", f"timeline:{entry.id}")
    if status != "AdminVerified":
        for request in db.scalars(select(Verification).where(
            Verification.complaint_id == issue.id, Verification.state == "pending"
        )):
            request.state = "cancelled"


def tokens(value):
    return set(TERM.findall(value.lower())) - STOP


def similarity(a, b):
    left, right = tokens(a), tokens(b)
    return len(left & right) / max(1, min(len(left), len(right)))


def distance(a, b, c, d):
    if None in (a, b, c, d):
        return math.inf
    delta_lat, delta_lng = math.radians(c - a), math.radians(d - b)
    h = math.sin(delta_lat / 2)**2 + math.cos(math.radians(a)) * math.cos(math.radians(c)) * math.sin(delta_lng / 2)**2
    return 12742 * math.asin(min(1, math.sqrt(h)))


def matching_issue(db, data):
    issues = db.scalars(select(Complaint).where(
        Complaint.category == data["category"], Complaint.status != "Completed"
    ).order_by(Complaint.created_at, Complaint.id).with_for_update())
    for issue in issues:
        exact_place = " ".join(TERM.findall(issue.location.lower())) == " ".join(TERM.findall(data["location"].lower()))
        separation = distance(issue.lat, issue.lng, data.get("lat"), data.get("lng"))
        same_place = separation <= .18 or (separation == math.inf and exact_place)
        overlap = similarity(issue.description, data["description"])
        identical = issue.description.strip().casefold() == data["description"].strip().casefold()
        if same_place and (identical or (overlap >= .65 and len(tokens(issue.description) & tokens(data["description"])) >= 2)):
            return issue
    return None


def priority(db, issue, urgency=None):
    old = issue.priority
    manual = sum(row["points"] for row in issue.priority_reasons if row["label"] == "Department escalation")
    severity = next((r["points"] for r in issue.priority_reasons if r["label"] == "Severity"), 35)
    severity = max(severity, {"low": 25, "normal": 35, "high": 65, "critical": 90}.get(urgency, 0)) if old else {
        "low": 25, "normal": 35, "high": 65, "critical": 90
    }.get(urgency, 35)
    count = db.scalar(select(func.count()).select_from(Reporter).where(Reporter.complaint_id == issue.id))
    points = [("Severity", severity), ("Additional independent reports", min(20, max(0, count - 1) * 5)),
              ("SLA exceeded", 15 if issue.sla_flag else 0), ("Department escalation", manual)]
    issue.priority_reasons = [{"label": label, "points": amount} for label, amount in points if amount]
    issue.priority = min(100, sum(amount for _, amount in points))


def submit_draft(db, user, draft_id):
    require(user, "citizen")
    take_intake_lock(db)
    draft = db.scalar(select(Draft).where(Draft.id == draft_id, Draft.owner_id == user.id).with_for_update())
    if not draft:
        bad("This preview is unavailable.", 404)
    if draft.complaint_id:
        return db.get(Complaint, draft.complaint_id), draft.linked
    data = draft.data
    media = media_for(db, user, data["media_ids"])
    issue = matching_issue(db, data)
    linked = issue is not None
    if not issue:
        issue = Complaint(id=f'CV-{secrets.token_hex(4).upper()}', department_id=data["category"],
                          category=data["category"], title=data["title"], description=data["description"],
                          location=data["location"], lat=data.get("lat"), lng=data.get("lng"), public=data["public"])
        db.add(issue)
        db.flush()
    if not reporter(db, user, issue):
        db.add(Reporter(complaint_id=issue.id, user_id=user.id))
    report = Report(complaint_id=issue.id, user_id=user.id, original=data["original"], details=data)
    db.add(report)
    db.flush()
    evidence = attach(db, issue, media, "original", report.id)
    previous = issue.priority
    priority(db, issue, data["urgency"])
    issue.updated_at = now()
    for key in data.get("confirmed_content", []):
        content = db.get(Content, key)
        if content and content.owner_id == user.id:
            content.confirmed = True
    if linked:
        audit(db, user, "duplicate_linked", issue.id, report=report.id)
        notify(db, user.id, issue, f"Your report was linked to {issue.id}. Its priority was reviewed.", f"report:{report.id}")
    else:
        db.add(Timeline(complaint_id=issue.id, actor_id=user.id, status=issue.status,
                        reason="Complaint submitted and assigned to " + DEPARTMENTS[issue.department_id],
                        evidence_ids=evidence))
        audit(db, user, "complaint_created", issue.id, department=issue.department_id, report=report.id)
        notify(db, user.id, issue, f"Complaint {issue.id} was submitted.", f"report:{report.id}")
    if previous != issue.priority:
        audit(db, user, "priority_changed", issue.id, previous=previous, updated=issue.priority, reasons=issue.priority_reasons)
    settings = config(db)
    if issue.public and previous < settings["priority_threshold"] <= issue.priority:
        for pref in db.scalars(select(Preference).where(Preference.nearby.is_(True))):
            if not db.get(Reporter, (issue.id, pref.user_id)) and distance(issue.lat, issue.lng, pref.lat, pref.lng) <= settings["verification_km"]:
                notify(db, pref.user_id, issue, f"High-priority {issue.category} issue near your area.", f"nearby:{issue.id}")
    draft.complaint_id, draft.linked = issue.id, linked
    return issue, linked


def resolution_event(db, issue):
    return db.scalar(select(Timeline).where(
        Timeline.complaint_id == issue.id, Timeline.status == "AdminVerified"
    ).order_by(Timeline.id.desc()).limit(1))


def current_resolution(db, issue):
    event = resolution_event(db, issue)
    return event.evidence_ids if event else []


def issue_json(db, issue):
    count = db.scalar(select(func.count()).select_from(Reporter).where(Reporter.complaint_id == issue.id))
    return {**{key: getattr(issue, key) for key in (
        "id", "title", "description", "category", "status", "location", "lat", "lng", "verification_state",
        "priority", "priority_reasons", "created_at", "updated_at", "resolution", "sla_flag"
    )}, "department": DEPARTMENTS[issue.department_id], "reporters": count}


def evidence_json(db, row):
    media = db.get(Media, row.media_id)
    return {"id": row.id, "media_id": media.id, "kind": row.kind, "mime": media.mime, "name": media.name}


def can_publish_pin(db, user, issue):
    return user.role == "citizen" and db.scalar(select(Report.user_id).where(Report.complaint_id == issue.id)
        .order_by(Report.created_at, Report.id).limit(1)) == user.id


def can_edit_complaint(db, user, issue):
    if issue.status != "NotResolved" or not can_publish_pin(db, user, issue):
        return False
    other_reporter = db.scalar(select(Reporter.user_id).where(
        Reporter.complaint_id == issue.id, Reporter.user_id != user.id).limit(1))
    work_started = db.scalar(select(Timeline.id).where(
        Timeline.complaint_id == issue.id, Timeline.status != "NotResolved").limit(1))
    return other_reporter is None and work_started is None


def details(db, user, issue):
    evidence = []
    for row in db.scalars(select(Evidence).where(Evidence.complaint_id == issue.id).order_by(Evidence.created_at)):
        media = db.get(Media, row.media_id)
        if user.role == "admin" or media.owner_id == user.id or row.kind == "resolution":
            evidence.append(evidence_json(db, row))
    events = db.scalars(select(Timeline).where(Timeline.complaint_id == issue.id).order_by(Timeline.id))
    return issue_json(db, issue) | {"can_edit": can_edit_complaint(db, user, issue), "can_publish_pin": can_publish_pin(db, user, issue), "map_public": issue.public, "evidence": evidence, "timeline": [
        {"status": e.status, "previous": e.previous, "reason": e.reason, "at": e.created_at} for e in events
    ]}


def request_community(db, user, issue):
    settings = config(db)
    if issue.verification_state == "awaiting_community":
        bad("Community verification is already open.", 409)
    recent = db.scalar(select(Verification.id).where(
        Verification.complaint_id == issue.id,
        Verification.created_at > now() - timedelta(hours=1)
    ).limit(1))
    if recent:
        bad("A verification round was requested recently. Try again in an hour.", 429)
    eligible = [
        pref for pref in db.scalars(select(Preference).where(Preference.verify.is_(True)).order_by(Preference.user_id))
        if not db.get(Reporter, (issue.id, pref.user_id))
        and distance(issue.lat, issue.lng, pref.lat, pref.lng) <= settings["verification_km"]
    ]
    if not eligible:
        bad("No opted-in community verifiers are currently within range.", 409)
    for pref in eligible[:5]:
        request = Verification(complaint_id=issue.id, citizen_id=pref.user_id,
                               expires_at=now() + timedelta(hours=settings["verification_hours"]))
        db.add(request)
        db.flush()
        notify(db, pref.user_id, issue, f"Community verification requested for {issue.category} near your area.", f"verify:{request.id}")
    issue.verification_state = "awaiting_community"
    issue.updated_at = now()
    audit(db, user, "community_requested", issue.id, invited=min(5, len(eligible)))
    notify_reporters(db, issue, f"{issue.id} · Community verification requested.", f"community:{request.id}")


def cross_department(db, user, area, category=None):
    require(user, "admin")
    # An admin without a department membership must not receive a broad
    # cross-department view. Explicitly fail closed instead of relying on SQL
    # NOT IN (empty subquery) semantics.
    if not db.scalar(select(Membership.department_id).where(Membership.user_id == user.id).limit(1)):
        bad("A department assignment is required for this lookup.", 403)
    area = area.strip()
    if len(area) < 3 or len(area) > 100:
        bad("Enter a specific area or street.")
    rows = db.scalars(select(Complaint).where(
        Complaint.department_id.not_in(scope(db, user)),
        Complaint.status == "WorkInProgress"
    ).order_by(Complaint.priority.desc()).limit(1000))
    return [{"id": x.id, "department": DEPARTMENTS[x.department_id], "category": x.category,
             "location": x.location, "status": x.status}
            for x in rows if area.casefold() in x.location.casefold() and (not category or category == x.category)][:8]


def maintenance(db):
    cleanup_abandoned_media(db)
    open_issues = db.scalars(select(Complaint).where(Complaint.status.in_(("NotResolved", "WorkInProgress")),
        Complaint.sla_flag.is_(False), Complaint.created_at < now() - timedelta(hours=config(db)["sla_hours"]))
        .with_for_update(skip_locked=True))
    for issue in open_issues:
        issue.sla_flag = True
        previous = issue.priority
        priority(db, issue)
        audit(db, None, "sla_escalated", issue.id, previous=previous, updated=issue.priority)
        notify_reporters(db, issue, f"{issue.id} · The response target has passed. The issue was escalated.", f"sla:{issue.id}")
        notify_department(db, issue, f"{issue.id} · Response target exceeded.", f"sla:{issue.id}")
    expired = db.scalars(select(Verification.complaint_id).where(
        Verification.state == "pending", Verification.expires_at <= now()).distinct()).all()
    for key in expired:
        issue = db.scalar(select(Complaint).where(Complaint.id == key).with_for_update(skip_locked=True))
        if not issue:
            continue
        requests = db.scalars(select(Verification).where(
            Verification.complaint_id == key, Verification.state == "pending", Verification.expires_at <= now()
        )).all()
        for request in requests:
            request.state = "expired"
        db.flush()
        if requests and issue.verification_state == "awaiting_community" and not db.scalar(select(Verification.id).where(
            Verification.complaint_id == key, Verification.state == "pending").limit(1)):
            issue.verification_state = "awaiting_citizen"
            notify_reporters(db, issue, f"{key} · Community verification expired.", f"expired:{requests[0].id}")
            audit(db, None, "community_expired", key)
    for request in db.scalars(select(Verification).where(
        Verification.state == "pending", Verification.expires_at > now(),
        Verification.expires_at <= now() + timedelta(hours=12)
    ).with_for_update(skip_locked=True)):
        issue = db.get(Complaint, request.complaint_id)
        notify(db, request.citizen_id, issue, "Your community verification invitation expires soon.", f"reminder:{request.id}")


def cleanup_abandoned_media(db):
    """Remove expired, unsubmitted draft media without touching complaint evidence."""
    cutoff = now() - timedelta(hours=draft_media_retention_hours())
    take_intake_lock(db)

    stale = db.scalars(select(Draft).where(
        Draft.complaint_id.is_(None), Draft.created_at < cutoff
    ).with_for_update()).all()
    stale_ids = set()
    for draft in stale:
        stale_ids.update(draft.data.get("retained_media_ids", draft.data.get("media_ids", [])))
        db.delete(draft)

    remaining_draft_ids = set()
    for draft in db.scalars(select(Draft).where(Draft.complaint_id.is_(None))):
        remaining_draft_ids.update(draft.data.get("retained_media_ids", draft.data.get("media_ids", [])))

    # Evidence is the authoritative submitted-complaint reference. Drafts that
    # already have a complaint_id are also retained defensively if a legacy or
    # partially failed submission did not create evidence yet.
    protected_ids = set(db.scalars(select(Evidence.media_id)).all())
    for draft in db.scalars(select(Draft).where(Draft.complaint_id.is_not(None))):
        protected_ids.update(draft.data.get("retained_media_ids", draft.data.get("media_ids", [])))

    candidates = db.scalars(select(Media).where(
        Media.id.in_(stale_ids), Media.created_at < cutoff
    ).with_for_update()).all()
    for media in candidates:
        if media.id in protected_ids or media.id in remaining_draft_ids:
            continue
        for content in db.scalars(select(Content).where(Content.media_id == media.id)).all():
            db.delete(content)
        # The media_payloads foreign key cascades when the media row is removed.
        if not SERVERLESS:
            (MEDIA_ROOT / media.id).unlink(missing_ok=True)
        db.delete(media)
