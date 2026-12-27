"""Department chat commands use scoped complaint records, never model-generated IDs."""
import re

from sqlalchemy import func

from .agent import slim
from .db import Complaint
from .schemas import Action
from .services import get_issue, issue_json, media_for, query_queue

ID = re.compile(r"\bCV-[A-F0-9]{4,8}\b", re.I)
PRIORITY = re.compile(r"\b(?:priorit(?:y|ies|y works?)|urgent|top (?:work|issues?|complaints?|tasks?)|what should i work on)\b", re.I)
START = re.compile(r"(?:(?:ok(?:ay)?|please|yes)[, ]+)*(?:(?:i|we)(?: have|'ve)? (?:already )?)?"
                   r"(?:start(?:ed)? (?:the )?(?:work(?:ing)?|repair)|mark (?:it|this) (?:as )?in progress)"
                   r"(?: (?:on |for )?(?:this|it|the complaint|complaint|#|(?:the )?(?:first|second|third|fourth|fifth|top)(?: one)?)? *(?:CV-[A-F0-9]{4,8})?)?"
                   r"(?:[, ]+(?:so )?(?:please )?(?:change|update) (?:the )?status(?: (?:of|fo|for) (?:the )?complaint)?(?: to in progress)?)?[.! ]*", re.I)
REPAIR = re.compile(r"\b(?:close|resolve|fixed|repaired|patched|completed|evidence|after[- ]?photo|finished)\b", re.I)


def queue(db, user, text, place):
    query = query_queue(db, user).where(Complaint.status.in_(["NotResolved", "WorkInProgress"]))
    match = re.search(r"\b(?:near|in|around|at) (.+)", text, re.I)
    area = place.label if place else match[1].strip(" ?.").split(",")[0] if match else ""
    if place and place.lat is not None:
        query = query.where(Complaint.lat.between(place.lat - .05, place.lat + .05),
                            Complaint.lng.between(place.lng - .05, place.lng + .05))
    elif area:
        query = query.where(func.lower(Complaint.location).contains(area.lower(), autoescape=True))
    single = re.search(r"\b(?:top|highest)[ -]priority\b", text, re.I) and not re.search(
        r"\b(?:works|tasks|issues|complaints|queue|list|reports)\b", text, re.I)
    rows = db.scalars(query.order_by(Complaint.priority.desc(), Complaint.created_at, Complaint.id)
                      .limit(1 if single else 5)).all()
    items = [slim(issue_json(db, row)) for row in rows]
    where = f" near {area}" if area else " in your department"
    if not rows:
        return {"text": f"I found no open complaints{where}.", "queue": True}
    return {"text": f"Highest priority{where}: {rows[0].id} - {rows[0].title} (priority {rows[0].priority}).",
            "items": items, "queue": True}


async def handle(db, user, convo, payload, request, check, apply, submit):
    text = payload.text.strip()
    last = convo.messages[-1] if convo.messages and not payload.restart else {}
    draft = last.get("repair", {})
    images = [m.id for m in media_for(db, user, payload.media_ids) if m.mime.startswith("image/")]
    ids = list(dict.fromkeys(i.upper() for i in ID.findall(text)))
    start = START.fullmatch(text)
    if not images and not start and not re.search(r"\b(?:sla|rules|policy|calculated)\b", text, re.I) and (PRIORITY.search(text) or payload.place or
            (last.get("queue") and re.match(r"(?:check .*?in |near |in |around )", text, re.I))):
        return queue(db, user, text, payload.place)
    if draft and text.lower().strip(".!") in {"cancel", "stop", "never mind", "no"}:
        return {"text": "Repair submission cancelled. No status changed."}
    if len(ids) > 1 and (start or images or REPAIR.search(text)):
        return {"text": "Which single complaint should I use? Include its CV number."}
    items = last.get("items", [])
    target = ids[0] if ids else draft.get("id") or (items[0]["id"] if len(items) == 1 else None)
    if not target and items:
        number = re.search(r"\b(first|second|third|fourth|fifth|top)\b", text, re.I)
        if number:
            index = ["first","second","third","fourth","fifth"].index(number[1].lower().replace("top","first"))
            if index < len(items):
                target = items[index]["id"]
    if start or (last.get("choose_start") and ID.fullmatch(text)):
        if not target:
            return {"text": "Which complaint did you start? Send its CV number.", "choose_start": True}
        issue = get_issue(db, user, target)
        if issue.status == "NotResolved":
            apply(target, Action(action="start", approved=True), request, db, user)
            reply = f"{target} is now in progress."
        else:
            reply = f"{target} is already in progress." if issue.status == "WorkInProgress" else "This repair is already under review or complete."
        return {"text": reply, "items": [slim(issue_json(db, issue))]}
    if not images and not draft and re.search(r"\b(?:not|never|don't|do not|how|why|can i|show|list)\b|\?", text, re.I):
        return None
    if not images and not draft and not ids and re.search(r"\b(?:all|every|multiple|bulk)\s+(?:\w+\s+)?complaints?\b", text, re.I):
        return None
    if not (images or draft or REPAIR.search(text)):
        return None
    if draft and ids and draft.get("id") not in (None, target):
        draft = {}
    if not target:
        return {"text": "Which complaint is this evidence for? Send its CV number.",
                "repair": {"photos": images or draft.get("photos", [])}}
    issue = get_issue(db, user, target)
    if issue.status not in {"NotResolved", "WorkInProgress"}:
        return {"text": f"{target} is already under review or complete. No status changed."}
    if draft.get("ready") and submit.fullmatch(text) and not images:
        apply(target, Action(action="resolve", approved=True, media_ids=draft["photos"],
                             note=draft["summary"]), request, db, user)
        return {"text": f"Repair submitted for {target}. It is now awaiting verification by the reporter."}
    photos = images or draft.get("photos", [])
    if not photos:
        return {"text": f"Attach an after-photo for {target} so I can check the repair.", "repair": {"id": target}}
    checks = [await check(target, photo, db, user) for photo in photos]
    if any(not c["passed"] and not c.get("manual") for c in checks):
        failed = next(c for c in checks if not c["passed"] and not c.get("manual"))
        return {"text": f"I couldn't verify the repair for {target}. {failed['message']} No status changed. "
                        "Send a clearer photo of the same site or say retry.",
                "repair": {"id": target, "photos": photos}}
    manual = any(c.get("manual") for c in checks)
    summary = " ".join(c["message"] for c in checks if c["passed"])[:3000]
    if manual or not summary:
        if draft.get("needs_summary") and not images and not submit.fullmatch(text) and len(text) >= 5:
            summary = text
        else:
            return {"text": f"No automatic comparison is available for {target}. Review the photo and describe the completed work.",
                    "repair": {"id": target, "photos": photos, "needs_summary": True}}
    label = "Manual review required. Confirm you reviewed the photo." if manual else "The photos appear to show a completed repair."
    return {"text": f"{label}\nRepair summary for {target}: {summary}\nShall I submit this for reporter verification?",
            "repair": {"id": target, "photos": photos, "summary": summary, "ready": True}}
