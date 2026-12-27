import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import TypedDict
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from langgraph.graph import END, START, StateGraph
from sqlalchemy import func, select

from . import approval, providers
from .db import ChatThread, Complaint, Content, Draft, Media, Notification, Policy, Preference, Verification, now
from .map_region import in_south_india
from .schemas import Action, Chat, CommunityResponse
from .services import (
    DEPARTMENTS, can_publish_pin, config, cross_department, details, get_issue, issue_json, media_for,
    provenance, query_queue, tokens,
)

ROOT = Path(__file__).resolve().parent
POLICY_FILE = ROOT / "rag/documents/civic_prototype_general_policies.txt"
LIMIT = 3
ID_PATTERN = re.compile(r"\bCV-[A-F0-9]{4,8}\b", re.I)
KEYWORDS = {
    "roads": r"pothole|sidewalk|road|footpath|crater|गड्ढ|सड़क",
    "sanitation": r"garbage|trash|rubbish|waste|dumping|कचरा|गंदगी|litter|bin\b",
    "drainage": r"drain|water|flood|sewer|पानी|नाली|नल",
    "lighting": r"light|lamp|dark|बत्ती",
    "parks": r"park|tree|playground|bench|पार्क",
}


def policies():
    for section in POLICY_FILE.read_text().strip().split("\n# "):
        title, body = section.lstrip("# ").split("\n", 1)
        yield title, body.strip()


def retrieve(db, question):
    rows = [(row.section, row.text) for row in db.scalars(select(Policy))] or list(policies())
    query = tokens(question) - {"complaint", "complaints", "civicdesk", "prototype"}
    ranked = []
    for section, body in rows:
        score = 3 * len(query & tokens(section)) + len(query & tokens(body))
        if score:
            ranked.append((score, section, body))
    return [{"document": POLICY_FILE.name, "section": section, "text": body}
            for _, section, body in sorted(ranked, reverse=True)[:3]]


def rules(text, visual, role, pending=False):
    value = text.lower()
    matched = {key: re.findall(pattern, value) for key, pattern in KEYWORDS.items()}
    category = max(matched, key=lambda key: sum(len(term) for term in matched[key]))
    if not matched[category]:
        category = "unknown"
    observed = next((v["possible_category"] for v in visual if v["possible_category"] != "unknown"), "unknown")
    if role == "admin" and re.search(r"other department|cross.department|\bwork\b.*\b(?:on|in|near|at)\b", value):
        intent = "cross_department_query"
    elif role == "citizen" and re.search(r"\b(?:dispute|reopen|still there|still broken|still unresolved)\b", value):
        intent = "complaint_dispute"
    elif role == "citizen" and re.search(r"\b(?:confirm.*repair|verify.*repair|community verification|review.*evidence)\b", value) and not re.search(r"\b(?:rules|how|what)\b", value):
        intent = "complaint_verification"
    elif role == "citizen" and re.search(r"\b(?:already reported|previously reported|add.*(?:evidence|photo))\b", value):
        intent = "complaint_follow_up"
    elif ID_PATTERN.search(value) or re.search(r"my complaints|track|status|queue|priority|recent complaints", value):
        intent = "complaint_tracking"
    elif re.search(r"\b(?:policy|policies|rules|what is|how do|how long|how can|what are|eligible|sla)\b", value):
        intent = "general_question"
    elif re.fullmatch(r"(?:hi|hey|hello|thanks|thank you|good (?:morning|evening)|how are you)(?:[!.? ]+|[,.! ]+how are you[? ]*)?", value.strip()):
        intent = "casual_conversation"
    elif role == "citizen" and (pending or category != "unknown" or visual or re.search(r"\breport\b", value)):
        intent = "civic_complaint"
    else:
        intent = "unrelated_or_unsupported"
    return providers.Decision(intent=intent, category=category if category != "unknown" else observed,
        urgency="critical" if re.search(r"injur|live wire|collapse", value) else
        "high" if re.search(r"danger|unsafe|blocked|large|deep", value) else "normal",
        context_sufficiency=.85 if len(text.split()) >= 2 else .3,
        image_relevance=(.85 if observed != "unknown" else None),
        text_image_consistency=(.22 if observed != category else .94)
        if observed != "unknown" and category != "unknown" else None).model_dump()


class State(TypedDict, total=False):
    text: str
    original: str
    assets: list
    transcripts: list
    visuals: list
    decision: dict
    source: dict
    normalization: dict
    pending: dict | None
    question: str
    context: list
    place: dict | None
    request: Chat
    result: dict
    messages: list
    calls: list
    iterations: int
    work_area: str
    tool_items: list
    pending_repair: dict | None
    editing_draft: bool
    tool_approval: dict | None
    tool_command: dict | None


def definition(name, summary, fields=None, required=()):
    return {"type": "function", "function": {"name": name, "description": summary, "parameters": {
        "type": "object", "properties": {field: {"type": "string"} for field in (fields or ())},
        "required": list(required), "additionalProperties": False,
    }}}


def tool_def(name, summary, properties=None, required=()):
    return {"type": "function", "function": {"name": name, "description": summary, "parameters": {
        "type": "object", "properties": dict(properties or {}),
        "required": list(required), "additionalProperties": False,
    }}}


ALL_TOOLS = [
    tool_def("get_complaint", "Read a permitted complaint by ID, including status, priority, resolution, evidence metadata, and timeline.",
             {"id": {"type": "string", "description": "Complaint ID (e.g. CV-1234ABCD)."}}, ("id",)),
    tool_def("get_queue", "List permitted complaints with optional filtering by status, category, area, sort, days, or limit.",
             {"status": {"type": "string", "enum": ["NotResolved", "WorkInProgress", "AdminVerified", "Completed"]},
              "category": {"type": "string", "enum": list(DEPARTMENTS)},
              "area": {"type": "string", "description": "Filter by street or location substring."},
              "sort": {"type": "string", "enum": ["priority", "recent"]},
              "days": {"type": "integer", "minimum": 0, "maximum": 365},
              "limit": {"type": "integer", "minimum": 1, "maximum": 25}}),
    tool_def("find_cross_department_work", "[Admin only] Find ongoing WorkInProgress items by other departments in a specific street or area.",
             {"area": {"type": "string", "description": "Specific street or area (3-100 chars)."},
              "category": {"type": "string", "enum": list(DEPARTMENTS)}}, ("area",)),
    tool_def("get_complaint_summary", "Get aggregate complaint counts by status, high priority, and overdue SLA within the user's scope."),
    tool_def("get_public_issues", "List approximate public map pins for public complaints without exposing private details.",
             {"focus": {"type": "string", "description": "Optional complaint ID to prioritize."}}),
    tool_def("search_policies", "Search JanSetu prototype policy excerpts by question or topic.",
             {"query": {"type": "string"}}, ("query",)),
    tool_def("get_notifications", "List the current user's recent in-app notifications.",
             {"limit": {"type": "integer", "minimum": 1, "maximum": 25},
              "unread_only": {"type": "boolean"}}),
    tool_def("get_verifications", "List community verification invitations (own for citizens, scoped department complaints for admins)."),
    tool_def("get_preferences", "[Citizen only] Read nearby notification and community verification opt-in preferences."),
    tool_def("list_attached_media", "List media attachments available in the current message or pending repair context."),
    tool_def("compare_repair_images", "Compare a complaint's before and after photos using vision AI (read-only; always requires human review).",
             {"complaint_id": {"type": "string"}}, ("complaint_id",)),
    tool_def("verify_repair_images", "[Admin only] Verify an after-photo against a complaint's original photo and record the verification receipt required before submit_resolution.",
             {"complaint_id": {"type": "string"},
              "media_id": {"type": "string", "description": "32-char hex media ID of the admin's after-photo."}},
             ("complaint_id", "media_id")),
    tool_def("start_work", "[Admin only] Transition a NotResolved complaint in the admin's department to WorkInProgress.",
             {"complaint_id": {"type": "string"}}, ("complaint_id",)),
    tool_def("submit_resolution", "[Admin only] Submit verified repair evidence for reporter/community verification (AdminVerified). Never closes to Completed. Set confirmed=true only after explicit admin confirmation.",
             {"complaint_id": {"type": "string"},
              "note": {"type": "string", "description": "Summary of the completed repair."},
              "media_ids": {"type": "array", "items": {"type": "string"}, "description": "Verified after-photo media IDs."},
              "confirmed": {"type": "boolean", "description": "True only when the admin explicitly confirmed submission."}},
             ("complaint_id", "note", "media_ids")),
    tool_def("escalate_complaint", "[Admin only] Escalate priority (+10, max 100) on an active complaint with a reason.",
             {"complaint_id": {"type": "string"},
              "reason": {"type": "string"}}, ("complaint_id", "reason")),
    tool_def("return_unchecked_repair", "[Admin only] Reopen a legacy AdminVerified repair whose photos lack a verified VLM match.",
             {"complaint_id": {"type": "string"},
              "event_id": {"type": "integer", "description": "Optional timeline event ID of the unchecked repair."}},
             ("complaint_id",)),
    tool_def("add_follow_up_evidence", "[Citizen only] Attach follow-up evidence media to a complaint reported by the citizen.",
             {"complaint_id": {"type": "string"},
              "media_ids": {"type": "array", "items": {"type": "string"}},
              "note": {"type": "string"}}, ("complaint_id", "media_ids")),
    tool_def("confirm_repair", "[Citizen only] Confirm an AdminVerified repair to mark it Completed. Set confirmed=true only after explicit citizen confirmation.",
             {"complaint_id": {"type": "string"},
              "note": {"type": "string"},
              "media_ids": {"type": "array", "items": {"type": "string"}},
              "confirmed": {"type": "boolean"}}, ("complaint_id",)),
    tool_def("dispute_repair", "[Citizen only] Dispute an AdminVerified repair to reopen it as NotResolved.",
             {"complaint_id": {"type": "string"},
              "reason": {"type": "string"},
              "media_ids": {"type": "array", "items": {"type": "string"}},
              "confirmed": {"type": "boolean"}}, ("complaint_id", "reason")),
    tool_def("request_community_verification", "[Citizen only] Invite nearby opted-in community verifiers to review an AdminVerified repair.",
             {"complaint_id": {"type": "string"}}, ("complaint_id",)),
    tool_def("submit_community_verification", "[Citizen only] Submit an invited community verifier's observation and photo.",
             {"invitation_id": {"type": "string"},
              "outcome": {"type": "string", "enum": ["fixed", "unresolved"]},
              "feedback": {"type": "string"},
              "media_ids": {"type": "array", "items": {"type": "string"}},
              "confirmed": {"type": "boolean"}},
             ("invitation_id", "outcome", "feedback", "media_ids")),
    tool_def("publish_public_pin", "[Citizen only] Publish or update an approximate public map pin (South India bounds) for a complaint where the user is the original reporter.",
             {"complaint_id": {"type": "string"},
              "lat": {"type": "number", "minimum": -90, "maximum": 90},
              "lng": {"type": "number", "minimum": -180, "maximum": 180}},
             ("complaint_id", "lat", "lng")),
    tool_def("mark_notifications_read", "Mark all unread in-app notifications for the current user as read."),
]

TOOL_SCHEMAS = {tool["function"]["name"]: tool["function"]["parameters"] for tool in ALL_TOOLS}
MUTATING_TOOLS = {
    "start_work", "escalate_complaint", "return_unchecked_repair", "add_follow_up_evidence",
    "confirm_repair", "dispute_repair", "request_community_verification",
    "submit_community_verification", "publish_public_pin", "mark_notifications_read",
}


def valid_value(value, schema):
    kind = schema["type"]
    if kind == "string":
        return isinstance(value, str) and 0 < len(value.strip()) <= 4000 and value in schema.get("enum", [value])
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "array":
        return isinstance(value, list) and 0 < len(value) <= 8 and all(valid_value(item, schema["items"]) for item in value)
    numeric_type = (int,) if kind == "integer" else (int, float)
    return type(value) in numeric_type and schema.get("minimum", -1e9) <= value <= schema.get("maximum", 1e9)


def parse_tool_args(name, raw):
    args = json.loads(raw or "{}")
    schema = TOOL_SCHEMAS[name]
    fields = schema["properties"]
    if (not isinstance(args, dict) or not set(schema["required"]) <= args.keys() or not args.keys() <= fields.keys()
            or not all(valid_value(value, fields[key]) for key, value in args.items())):
        raise ValueError("Invalid tool arguments")
    return args


def proposed_action(name, args):
    return {"name": name, "args": {k: v for k, v in args.items() if k != "confirmed"}}


def proposal_text(proposal):
    name, args = proposal["name"], proposal["args"]
    label = {"return_unchecked_repair": "return the repair to the department queue",
             "submit_resolution": "submit the repair for reporter verification",
             "confirm_repair": "confirm and close the complaint",
             "dispute_repair": "dispute and reopen the complaint"}.get(name, name.replace("_", " "))
    target = args.get("complaint_id") or args.get("invitation_id") or ""
    note = args.get("reason") or args.get("feedback") or args.get("note") or ""
    pin = f' at {args["lat"]}, {args["lng"]}' if name == "publish_public_pin" else ""
    outcome = f' as {args["outcome"]}' if name == "submit_community_verification" else ""
    photos = f' with {len(args["media_ids"])} attachment(s)' if args.get("media_ids") else ""
    description = f"{label.capitalize()} {target}{pin}{outcome}{photos}".strip()
    return f"{description}. {note + ' ' if note else ''}Reply yes to confirm."


def _tool_request(request, call_id, user_id):
    if request is None:
        return None
    key = str(uuid5(NAMESPACE_URL, f"jansetu-tool:{user_id}:{call_id}"))
    return SimpleNamespace(
        url=request.url,
        headers={"Idempotency-Key": key},
        query_params=getattr(request, "query_params", {}),
        is_tool_call=True,
    )


# Generic descriptions don't identify a place a repair crew can find.
GENERIC_LOCATION = set("""
a an the this that my our some your near nearby next to in on at by outside behind front of
here there somewhere around area locality place location city town village neighborhood neighbourhood
road rd street st lane junction crossing footpath pavement sidewalk highway bridge main service side
park bench school hospital bus stop market shop building house home office station gate corner
middle center centre opposite across from right left just very close it is its and pothole
i don t know unknown same yes no please help me fix submit report that s
big deep huge large small broken bad unsafe dangerous busy damaged urgent immediately urgently
asap now today yesterday again still only can you tell what why how where which name not sure
of course around here somewhere nearby there its full holes potholes water garbage traffic
""".split())


def usable_place(place):
    if not place:
        return False
    if place.get("lat") is not None and place.get("lng") is not None:
        return True
    label = place["label"].casefold().strip(" .!?,")
    if label in {"सड़क", "सड़क पर", "मेरे घर के पास", "यहाँ", "রাস্তা", "রাস্তায়", "এখানে"}:
        return False
    if "?" in label or re.search(r"\b(?:no idea|don.t know|can.t say|i dunno)\b", label):
        return False
    return bool(set(re.findall(r"\w+", label)) - GENERIC_LOCATION)


def named_place(text, *, follow_up=False):
    if follow_up and "?" in text:
        return None
    # Prefer specific landmarks over a preceding generic phrase like "on the road".
    parts = re.split(r"\b(?:in front of|next to|outside|opposite|near|at|on|in|beside|behind)\s+", text, flags=re.I)
    candidates = parts[1:] or ([text] if follow_up else [])
    for part in candidates:
        label = re.split(r"[.!?\n]", part)[0].strip(" ,")[:250]
        # Temporal phrases are not usable locations. In particular, a
        # contradictory lighting report such as "not turned on for several
        # days" must not turn its duration into the complaint location.
        if re.fullmatch(r"(?:for|since)\s+(?:several|many|a few|\d+)\s+(?:day|days|week|weeks|month|months|hour|hours)\b.*", label, re.I):
            continue
        candidate = {"label": label, "lat": None, "lng": None}
        if usable_place(candidate):
            return candidate
    return None


def create_graph(db, user, conversation, tool_handlers=None):
    settings = config(db)
    handlers = tool_handlers or {}

    async def preprocess(state):
        request = state["request"]
        pending = None if request.restart or state.get("editing_draft") else conversation.pending
        original = request.text.strip()
        if pending and re.fullmatch(r"(?:continue with )?text only[.! ]*", original, re.I):
            request.text_only = True
            original = ""
        assets = media_for(db, user, request.media_ids)
        transcripts = []
        for key in request.transcripts:
            row = db.get(Content, key)
            if row and row.owner_id == user.id and row.kind == "transcript" and row.media_id in request.media_ids:
                transcripts.append({"id": key, "text": row.data["text"], "language": row.language})
        if pending:
            known = {x["id"] for x in transcripts}
            transcripts = [*pending["transcripts"], *(x for x in transcripts if x["id"] not in known)]
            assets = media_for(db, user, list(dict.fromkeys([*pending["media_ids"], *request.media_ids])))
        place = request.place.model_dump() if request.place else pending.get("place") if pending else None
        text = original
        if pending:
            if pending["waiting"] == "location":
                place = request.place.model_dump() if request.place else named_place(original, follow_up=True)
                text = pending["text"]
            elif not original:
                text = pending["text"]
            elif pending["waiting"] == "description":
                text = f'{pending["text"]} {original}'.strip() if pending["text"] else original
        if not usable_place(place):
            place = named_place(text)
        active_images = [m for m in assets if m.mime.startswith("image/")][-3:]
        exclude_images = request.text_only or (pending and pending.get("text_only") and not request.media_ids)
        if exclude_images:
            active_images = []
        elif pending and request.media_ids and pending["waiting"] == "consistency":
            replacement = [m for m in active_images if m.id in request.media_ids]
            active_images = replacement or active_images
        visuals = []
        if active_images:
            async def inspect_image(media):
                cached = db.scalar(select(Content).where(Content.owner_id == user.id, Content.media_id == media.id,
                    Content.kind == "visual_observation").order_by(Content.created_at.desc()).limit(1))
                if cached and "source" in cached.data and "error" not in cached.data:
                    source = cached.data["source"]
                    return providers.Result(cached.data, source["provider"], source["model"], source.get("fallback", False))
                return await providers.analyse(media)

            results = await asyncio.gather(*(inspect_image(m) for m in active_images), return_exceptions=True)
            for media, result in zip(active_images, results):
                if isinstance(result, providers.ProviderError):
                    visuals.append({"media": media.id, "error": result.category, "possible_category": "unknown"})
                elif isinstance(result, BaseException):
                    raise result
                else:
                    visuals.append(result.value | {"media": media.id, "source": result.metadata})
        return {"assets": assets, "visuals": visuals, "text": text[:4000], "original": original,
                "place": place, "pending": pending, "transcripts": transcripts}

    async def classify(state):
        description = state["text"]
        previous = conversation.messages[-1] if conversation.messages and not state["request"].restart else {}
        pending_tool = previous.get("tool_approval")
        pattern = handlers.get("submit_pattern")
        if pending_tool and pattern and pattern.fullmatch(state["original"].strip()) and not (state["request"].media_ids or state["request"].place):
            return {"tool_command": pending_tool, "decision": {"intent": "complaint_tracking"}}
        previous = conversation.messages[-1] if conversation.messages and not state["request"].restart else {}
        if (user.role == "admin" and previous.get("needs") == "work_area"
                and 3 <= len(description) <= 100 and "?" not in description):
            return {"work_area": description, "decision": {"intent": "cross_department_query", "category": "unknown"}}
        normalization = {}
        if state["transcripts"] and description:
            try:
                result = await providers.run("summary", messages=[
                    {"role": "system", "content": "Copyedit the user text for grammar only. Preserve all facts and intent, "
                     "add no information, keep the same language, and return only the revised text."},
                    {"role": "user", "content": description},
                ])
                candidate = (result.value.get("content") or "").strip()
                if candidate and len(candidate) <= 4000:
                    description = candidate
                    normalization = result.metadata
            except providers.ProviderError:
                pass
        labelled = {"description": {"origin": "user-confirmable" if normalization else "user-provided",
                                    "text": description},
                    "audio_transcripts": [{"origin": "AI-generated from user audio", "text": t["text"]}
                                          for t in state["transcripts"]],
                    "observations": state["visuals"], "location_provided": bool(state["place"]),
                    "pending_report": bool(state["pending"]), "account_role": user.role}
        try:
            result = await providers.run("jev", state=labelled, questions=providers.QUESTIONS)
            decision, source = result.value, result.metadata
        except providers.ProviderError as exc:
            if exc.category != "configuration_required" and exc.retryable:
                raise HTTPException(503, "The configured AI providers are temporarily unavailable. Your message is still in the composer. Please retry.") from exc
            if not exc.retryable:
                raise HTTPException(422, "The classifier could not accept this input. Revise the message and try again.") from exc
            decision = rules(description, state["visuals"], user.role, bool(state["pending"]))
            source = {"provider": "local", "model": "rules", "fallback": True, "reason": exc.category}
        if state["pending"] and state["pending"]["waiting"] == "location" and not state["request"].media_ids:
            # A street name is a continuation of the classified report.
            decision = state["pending"].get("decision") or decision
        if not state["visuals"]:
            decision["text_image_consistency"] = decision["image_relevance"] = None
        if not state["transcripts"]:
            decision["audio_text_consistency"] = None
        if not description:
            decision["text_image_consistency"] = None
        intent = decision["intent"]
        decision.update(domain="civic" if intent not in ("casual_conversation", "unrelated_or_unsupported") else "general",
                        workflow=intent, planner_required=intent != "civic_complaint",
                        policy_required=intent == "general_question",
                        duplicate_search_required=intent == "civic_complaint",
                        context_requirements={"complaint_history": intent.startswith("complaint_"),
                                              "department_work": intent == "cross_department_query"})
        return {"decision": decision, "source": source, "text": description, "normalization": normalization}

    def choose(state):
        if state.get("tool_command"):
            return "context"
        request = state["request"]
        continuing = state["pending"] and (request.place or request.media_ids or request.text_only)
        evidence_first = not state["text"] and (request.place or request.media_ids)
        if user.role == "citizen" and (state.get("editing_draft") or state["decision"]["intent"] == "civic_complaint" or continuing or evidence_first):
            return "intake"
        return "context"

    def intake(state):
        decision = state["decision"]
        request = state["request"]
        text = state["text"]
        images = state["visuals"]
        place = state["place"]
        raw = provenance(db, user, "message", "user-provided", "text", {"text": state["original"]})
        parents = [entry["id"] for entry in state["transcripts"]]
        canonical = provenance(db, user, "canonical", "AI-generated" if state["normalization"] else "user-provided",
                               "audio" if parents else "text", {"text": text, "transcripts": parents},
                               parent=raw, model=state["normalization"])
        for image in images:
            provenance(db, user, "visual_observation", "AI-generated", "image", image,
                       media=image["media"], model=image.get("source"))
        ids = [m.id for m in state["assets"]]
        score = decision["text_image_consistency"]
        relevance = decision["image_relevance"]
        threshold = settings["consistency"]
        waiting = None
        contradictory_lighting = bool(re.search(
            r"\b(?:working|works|functional)\b.*\b(?:not|hasn't|has not|never)\b.*\b(?:turn(?:ed)?|light)\b"
            r"|\b(?:not|hasn't|has not|never)\b.*\b(?:turn(?:ed)?|light)\b.*\b(?:working|works|functional)\b",
            text, re.I | re.S)) and decision.get("category") == "lighting"
        if images and (any(i.get("error") for i in images) or (score is not None and score < threshold)
                       or (relevance is not None and relevance < threshold)):
            waiting = "consistency"
            observations = "; ".join(o for image in images for o in image.get("observations", []))[:280]
            answer = ("The image and description need another look. " + (observations + " " if observations else "") +
                      "Describe what the image shows, attach a replacement, or continue with text only.")
        elif contradictory_lighting:
            waiting = "description"
            answer = "Your description says the streetlight is working but also has not turned on. Which part should I record as the problem?"
        elif not text or decision["category"] == "unknown":
            waiting = "description"
            answer = "What happened? Describe the civic issue in a few words so I can route it to the right department."
        elif not place:
            waiting = "location"
            answer = "Which street or nearby landmark is this on? You can also share your location."
        elif decision["context_sufficiency"] < .45 and not (state["pending"] and state["pending"]["waiting"] == "location"):
            waiting = "description"
            answer = "What needs repair at this location?"
        decision["clarification_required"] = bool(waiting)
        classification = provenance(db, user, "classification", "AI-generated", "text", decision,
                                    parent=canonical, model=state["source"])
        if waiting:
            return {"result": {"text": answer, "needs": waiting}, "pending": {
                "waiting": waiting, "decision": decision, "text": text or state["original"], "media_ids": ids, "place": place,
                "transcripts": state["transcripts"], "text_only": request.text_only or bool(state["pending"] and state["pending"].get("text_only") and not request.media_ids),
            }}
        draft = Draft(owner_id=user.id, data={
            "thread": conversation.id if isinstance(conversation, ChatThread) else "main",
            "title": text.split("\n")[0][:86], "description": text, "original": state["original"] or text,
            "location": place["label"], "lat": place["lat"], "lng": place["lng"],
            "category": decision["category"], "urgency": decision["urgency"],
            "media_ids": [m.id for m in state["assets"] if m.mime.startswith("audio/") or m.id in {i["media"] for i in images}],
            "retained_media_ids": ids, "original_transcripts": state["transcripts"], "assessment": decision,
            "classification_id": classification, "source": state["source"], "visuals": images,
            "confirmed_content": [canonical, *parents], "public": request.public,
        })
        db.add(draft)
        db.flush()
        approval.start(db, "intake", draft.id)
        return {"result": {"text": "Here's your complaint preview. Shall I submit it for you?",
                           "preview": {"id": draft.id, "description": text, "location": place["label"],
                                       "has_coordinates": place["lat"] is not None and place["lng"] is not None,
                                       "department": DEPARTMENTS[decision["category"]], "urgency": decision["urgency"],
                                       "evidence_count": len(draft.data["media_ids"])}}, "pending": None}

    def context(state):
        intent = state["decision"]["intent"]
        passages = retrieve(db, state["text"]) if intent == "general_question" else []
        role_file = "admin" if user.role == "admin" else "citizen"
        prompt = (ROOT / "prompts/shared_rules.txt").read_text() + (ROOT / f"prompts/{role_file}_system_prompt.txt").read_text()
        prompt += "\nReply in the language of the latest user message. Use only English or an Indian language. Use English when unclear. Keep replies brief and plain, without Markdown. Users can approve a preview with a natural reply like yes or approve or reply fixed, still broken, or request community verification with a complaint ID. Never direct them to buttons or request coordinates. Do not claim the submission service is down or promise a later alert without a tool result. Administrators can NEVER close a complaint directly to Completed; final closure always requires citizen or authorised community verification. Always verify repair photos with verify_repair_images and ask for explicit confirmation before calling submit_resolution, confirm_repair, dispute_repair, or submit_community_verification with confirmed=true. Enforce role limits using tool results; never claim a restricted action succeeded. Routing: " + json.dumps(state["decision"])
        if intent == "cross_department_query":
            prompt += "\nAsk for a street or area if it is missing. Otherwise look up ongoing work with the tool before answering."
        if state.get("work_area"):
            prompt += "\nThe latest user message supplies the area you asked for. Use it in find_cross_department_work."
        if passages:
            prompt += "\nPrototype policy excerpts: " + json.dumps(passages)
        attached = [{"id": m.id, "name": m.name, "mime": m.mime} for m in state.get("assets", [])]
        if attached:
            prompt += "\nCurrent attached media: " + json.dumps(attached)
        recent = [] if state["request"].restart else conversation.messages[-10:]
        start = max((i for i, message in enumerate(recent) if message.get("restart")), default=0)
        last_assistant = next((m for m in reversed(recent[start:]) if m.get("role") == "assistant"), {})
        if last_assistant.get("items"):
            prompt += "\nRecently referenced complaints: " + json.dumps(last_assistant["items"][:6])
        if last_assistant.get("repair"):
            prompt += "\nPending repair draft: " + json.dumps(last_assistant["repair"])
        history = [{"role": m["role"], "content": m["text"]} for m in recent[start:]]
        return {"messages": [{"role": "system", "content": prompt}, *history,
                             {"role": "user", "content": state["text"]}], "context": passages, "iterations": 0,
                "tool_items": [], "pending_repair": None}

    def available(state):
        intent = state["decision"]["intent"]
        by_name = {tool["function"]["name"]: tool for tool in ALL_TOOLS}
        if intent == "cross_department_query":
            preferred = ["find_cross_department_work"]
        elif intent.startswith("complaint_"):
            preferred = ["get_complaint", "get_queue"]
        else:
            preferred = []
        ordered = [by_name[name] for name in preferred if name in by_name]
        ordered.extend(tool for tool in ALL_TOOLS if tool["function"]["name"] not in preferred)
        return ordered

    def completed_lookup(state):
        ids = {call.get("id") for message in state["messages"] if message["role"] == "assistant"
               for call in message.get("tool_calls", []) if isinstance(call, dict)
               and isinstance(call.get("function"), dict)
               and call["function"].get("name") in {"get_complaint", "get_queue", "find_cross_department_work"}}
        for message in reversed(state["messages"]):
            if message["role"] != "tool" or message["tool_call_id"] not in ids:
                continue
            value = json.loads(message["content"])
            if isinstance(value, list) or isinstance(value, dict) and "id" in value:
                items = state.get("tool_items") or []
                text = "Here are the complaints I found." if items else "No matching complaints were found."
                return {"text": text, "items": items}
        return None

    async def planner(state):
        if state.get("tool_command"):
            command = state["tool_command"]
            if not state["iterations"]:
                return {"calls": [{"id": conversation.messages[-1]["content_id"], "function": {
                    "name": command["name"], "arguments": json.dumps(command["args"]),
                }}]}
            value = json.loads(state["messages"][-1]["content"])
            result = {"text": value.get("error") or value.get("message") or
                      f'{command["name"].replace("_", " ").capitalize()} completed.'}
            if state.get("tool_items"):
                result["items"] = state["tool_items"]
            return {"calls": [], "result": result}
        if state.get("tool_approval"):
            proposal = state["tool_approval"]
            result = {"text": proposal_text(proposal), "tool_approval": proposal}
            if state.get("pending_repair"):
                result["repair"] = state["pending_repair"]
            return {"calls": [], "result": result}
        tools = available(state)
        intent = state["decision"]["intent"]
        maxed = state["iterations"] >= LIMIT
        if maxed:
            result = completed_lookup(state) or {"text": "I reached the lookup limit. Ask about one complaint or area at a time."}
            return {"calls": [], "result": result}
        if intent == "general_question" and not state["context"] and not providers.configured(db, "conversation"):
            return {"calls": [], "result": {"text": "The prototype policy does not cover that question."}}
        try:
            cap = "conversation" if intent == "casual_conversation" else "planner"
            result = await providers.run(cap, messages=state["messages"], tools=tools)
            msg = result.value
            calls = (msg.get("tool_calls") or [])[:3] if tools else []
            if calls:
                return {"calls": calls, "messages": [*state["messages"], {"role": "assistant", "content": msg.get("content"),
                                                                        "tool_calls": calls}]}
            answer = msg.get("content") or "I couldn’t answer that request."
            if providers.pending_reply(msg):
                raise HTTPException(503, "I couldn't finish that lookup. Please retry or choose another model in Settings.")
            response = {"text": answer, "sources": state["context"]}
            if state.get("tool_items"):
                response["items"] = state["tool_items"]
            if state.get("pending_repair"):
                response["repair"] = state["pending_repair"]
            if intent == "cross_department_query" and not state["iterations"] and not state.get("work_area") and "?" in answer:
                response["needs"] = "work_area"
            return {"calls": [], "result": response}
        except providers.ProviderError as exc:
            if exc.category != "configuration_required":
                found = completed_lookup(state) if exc.retryable else None
                if found:
                    return {"calls": [], "result": found}
                raise HTTPException(503, "The configured conversation providers are temporarily unavailable. Please retry.") from exc
            tool_output = [m for m in state["messages"] if m["role"] == "tool"]
            if tool_output:
                data = json.loads(tool_output[-1]["content"])
                if isinstance(data, list):
                    answer = "\n".join(f'{x["id"]} · {x.get("title", x.get("department"))} · {x["status"]} · {x["location"]}'
                                       for x in data) or "No matching complaints or ongoing work were found."
                    guides = {
                        "complaint_dispute": "Open the complaint to dispute its resolution or add evidence.",
                        "complaint_verification": "Open the complaint to review the evidence, confirm the repair, or request community verification.",
                        "complaint_follow_up": "Open a complaint to add new evidence.",
                    }
                    if data and intent in guides:
                        answer = guides[intent]
                    return {"calls": [], "result": {"text": answer, "items": data}}
                return {"calls": [], "result": {"text": data.get("error") or
                    f'{data["id"]} · {data["title"]} · {data["status"]} · {data["location"]}',
                    "items": [data] if "id" in data else []}}
            if intent == "cross_department_query" and user.role == "admin":
                place = re.search(r"\b(?:in|on|near|at)\s+([^?.!]+)", state["text"], re.I)
                area = state.get("work_area") or (place[1] if place else "")
                if not area:
                    return {"calls": [], "result": {"text": "Which street or area should I check?", "needs": "work_area"}}
                args = {"area": area, **({"category": state["decision"]["category"]} if state["decision"]["category"] != "unknown" else {})}
                return {"calls": [{"id": "local-lookup", "function": {"name": "find_cross_department_work", "arguments": json.dumps(args)}}]}
            if intent.startswith("complaint_"):
                match = ID_PATTERN.search(state["text"])
                name, args = ("get_complaint", {"id": match[0]}) if match else ("get_queue", {})
                return {"calls": [{"id": "local-lookup", "function": {"name": name, "arguments": json.dumps(args)}}]}
            if state["context"]:
                answer = "\n\n".join(f'{p["text"]} [{p["section"]}]' for p in state["context"])
            elif intent == "casual_conversation":
                answer = "Hi! I can help you report a civic issue, check a complaint, or answer questions about JanSetu."
            else:
                answer = "The conversation provider is unavailable. I can still help with civic reports and prototype policy questions."
            return {"calls": [], "result": {"text": answer, "sources": state["context"]}}

    async def execute(state, node_name):
        output = []
        collected_items = list(state.get("tool_items") or [])
        pending_repair = state.get("pending_repair")
        recent = [] if state["request"].restart else conversation.messages[-10:]
        last_assistant = next((m for m in reversed(recent) if m.get("role") == "assistant"), {})
        last_repair = last_assistant.get("repair") or {}
        req = handlers.get("request")
        pattern = handlers.get("submit_pattern")
        user_confirmed = bool(pattern and pattern.fullmatch(state["original"].strip())
                              and not (state["request"].media_ids or state["request"].place))
        tool_approval = state.get("tool_approval")
        remaining = state["calls"][1:]
        allowed_media = set(re.findall(r"\b[a-f0-9]{32}\b", state["original"])) | set(state["request"].media_ids) | set(last_repair.get("photos", []))
        allowed_media.update(state.get("pending_repair", {}).get("photos", []) if state.get("pending_repair") else [])
        if state.get("tool_command"):
            allowed_media.update(state["tool_command"]["args"].get("media_ids", []))

        def track_item(item):
            if isinstance(item, dict) and "id" in item and not any(x.get("id") == item["id"] for x in collected_items):
                collected_items.append(item)

        def require_handler(key):
            fn = handlers.get(key)
            if not fn:
                raise HTTPException(503, f"Tool handler '{key}' is unavailable in this context.")
            return fn

        for item in state["calls"][:1]:
            call_id = item.get("id", "invalid") if isinstance(item, dict) else "invalid"
            try:
                function = item["function"]
                name = function["name"]
                if name not in TOOL_SCHEMAS or name != node_name:
                    raise ValueError("Tool unavailable")
                args = parse_tool_args(name, function["arguments"])
                description = next(tool["function"]["description"] for tool in ALL_TOOLS if tool["function"]["name"] == name)
                if ((description.startswith("[Admin only]") and user.role != "admin")
                        or (description.startswith("[Citizen only]") and user.role != "citizen")):
                    raise HTTPException(403, "This action is unavailable for your account.")
                if (set(args.get("media_ids", [])) | ({args["media_id"]} if "media_id" in args else set())) - allowed_media:
                    raise HTTPException(422, "Attach the evidence in this chat before using it.")
                if name in MUTATING_TOOLS and proposed_action(name, args) != state.get("tool_command"):
                    if args.get("complaint_id"):
                        get_issue(db, user, args["complaint_id"])
                    if name == "submit_community_verification":
                        invitation = db.get(Verification, args["invitation_id"])
                        if not invitation or invitation.citizen_id != user.id:
                            raise HTTPException(404, "Verification invitation not found.")
                    if not tool_approval:
                        tool_approval = proposed_action(name, args)
                    value = {"status": "confirmation_required", "message": "Ask for approval before applying this action."}
                elif name == "get_complaint":
                    if not isinstance(args.get("id"), str):
                        raise ValueError("Invalid id")
                    issue = get_issue(db, user, args["id"])
                    if set(args) == {"id"} and state.get("decision", {}).get("intent", "").startswith("complaint_"):
                        value = slim(issue_json(db, issue))
                        track_item(value)
                    else:
                        detail = details(db, user, issue)
                        track_item(slim(detail))
                        value = {
                            **detail,
                            "created_at": str(detail["created_at"]),
                            "updated_at": str(detail["updated_at"]),
                        }
                elif name == "get_queue":
                    query = query_queue(db, user)
                    if args.get("status"):
                        query = query.where(Complaint.status == args["status"])
                    if args.get("category"):
                        query = query.where(Complaint.category == args["category"])
                    if args.get("area"):
                        query = query.where(func.lower(Complaint.location).contains(str(args["area"]).strip().lower(), autoescape=True))
                    if args.get("days"):
                        from datetime import timedelta
                        from .db import Report
                        since = now() - timedelta(days=int(args["days"]))
                        if user.role == "citizen":
                            query = query.where(Complaint.id.in_(select(Report.complaint_id).where(
                                Report.user_id == user.id, Report.created_at >= since)))
                        else:
                            query = query.where(Complaint.created_at >= since)
                    order = (Complaint.updated_at.desc(),) if args.get("sort") == "recent" else (
                        Complaint.priority.desc(), Complaint.created_at)
                    limit = max(1, min(25, int(args.get("limit") or 6)))
                    value = [slim(issue_json(db, issue)) for issue in db.scalars(query.order_by(*order, Complaint.id).limit(limit))]
                    for row in value:
                        track_item(row)
                elif name == "find_cross_department_work":
                    if not isinstance(args.get("area"), str):
                        raise ValueError("Invalid area")
                    value = cross_department(db, user, args["area"], args.get("category"))
                    for row in value:
                        track_item(row)
                elif name == "get_complaint_summary":
                    scoped = query_queue(db, user).subquery()
                    columns = scoped.c
                    counts = db.execute(select(
                        func.count().label("total"),
                        func.count().filter(columns.priority >= 65).label("high"),
                        func.count().filter(columns.sla_flag.is_(True), columns.status.in_(["NotResolved", "WorkInProgress"])).label("overdue"),
                        *(func.count().filter(columns.status == s).label(s)
                          for s in ("NotResolved", "WorkInProgress", "AdminVerified", "Completed"))
                    )).mappings().one()
                    value = dict(counts)
                elif name == "get_public_issues":
                    from .map_region import SOUTH_INDIA_BOUNDS, in_south_india as _in_si
                    south, west, north, east = SOUTH_INDIA_BOUNDS
                    focus = str(args.get("focus") or "")
                    rows = db.scalars(select(Complaint).where(Complaint.public.is_(True),
                        Complaint.lat.between(south, north), Complaint.lng.between(west, east))
                        .order_by((Complaint.id == focus).desc(), Complaint.priority.desc()).limit(50))
                    value = [{"id": r.id, "category": r.category, "status": r.status,
                              "lat": round(r.lat, 2), "lng": round(r.lng, 2)}
                             for r in rows if _in_si(r.lat, r.lng)][:25]
                elif name == "search_policies":
                    if not isinstance(args.get("query"), str):
                        raise ValueError("Invalid query")
                    value = retrieve(db, args["query"])
                elif name == "get_notifications":
                    limit = max(1, min(25, int(args.get("limit") or 10)))
                    query = select(Notification).where(Notification.user_id == user.id)
                    if args.get("unread_only"):
                        query = query.where(Notification.read.is_(False))
                    rows = db.scalars(query.order_by(Notification.created_at.desc(), Notification.id).limit(limit))
                    value = [{"id": r.id, "message": r.message, "read": r.read, "complaint_id": r.complaint_id,
                              "at": str(r.created_at)} for r in rows]
                elif name == "get_verifications":
                    query = select(Verification)
                    if user.role == "citizen":
                        query = query.where(Verification.citizen_id == user.id)
                    else:
                        query = query.where(Verification.complaint_id.in_(query_queue(db, user).with_only_columns(Complaint.id)))
                    value = [{"id": r.id, "complaint_id": r.complaint_id, "state": r.state,
                              "expires_at": str(r.expires_at), "assessment": r.assessment}
                             for r in db.scalars(query.order_by(Verification.created_at.desc()).limit(25))]
                elif name == "get_preferences":
                    if user.role != "citizen":
                        raise HTTPException(403, "This action is unavailable for your account.")
                    row = db.get(Preference, user.id)
                    value = {k: getattr(row, k) for k in ("verify", "nearby", "lat", "lng")} if row else {"verify": False, "nearby": False}
                elif name == "list_attached_media":
                    current = [{"id": m.id, "name": m.name, "mime": m.mime, "source": "current_message"}
                               for m in state.get("assets", [])]
                    draft_photos = [{"id": pid, "source": "pending_repair"}
                                    for pid in last_repair.get("photos", [])
                                    if pid not in {x["id"] for x in current}]
                    value = current + draft_photos
                elif name == "compare_repair_images":
                    if not isinstance(args.get("complaint_id"), str):
                        raise ValueError("Invalid complaint_id")
                    comp_fn = require_handler("comparison_media")
                    issue = get_issue(db, user, args["complaint_id"])
                    before, after = comp_fn(db, issue)
                    if before and user.role == "citizen" and before.owner_id != user.id:
                        before = None
                    value = await providers.compare(before, after)
                elif name == "verify_repair_images":
                    if user.role != "admin":
                        raise HTTPException(403, "This action is unavailable for your account.")
                    check_fn = require_handler("check_repair_photo")
                    cid = str(args["complaint_id"]).upper()
                    mid = str(args["media_id"])
                    value = await check_fn(cid, mid, db, user)
                    if value.get("passed"):
                        photos = list(dict.fromkeys([*(last_repair.get("photos", []) if last_repair.get("id") == cid else []), mid]))
                        pending_repair = {"id": cid, "photos": photos, "summary": value.get("message", ""), "ready": True}
                    elif not value.get("manual"):
                        pending_repair = {"id": cid, "photos": [mid]}
                elif name == "start_work":
                    if user.role != "admin":
                        raise HTTPException(403, "This action is unavailable for your account.")
                    apply_fn = require_handler("apply_action")
                    cid = str(args["complaint_id"]).upper()
                    issue = get_issue(db, user, cid)
                    if issue.status == "WorkInProgress":
                        value = {"complaint_id": cid, "status": issue.status, "message": f"{cid} is already in progress."}
                    elif issue.status != "NotResolved":
                        value = {"complaint_id": cid, "status": issue.status, "message": f"{cid} is already under review or complete."}
                    else:
                        value = apply_fn(cid, Action(action="start", approved=True), _tool_request(req, call_id, user.id), db, user)
                    track_item(slim(issue_json(db, get_issue(db, user, cid))))
                elif name == "submit_resolution":
                    if user.role != "admin":
                        raise HTTPException(403, "This action is unavailable for your account.")
                    apply_fn = require_handler("apply_action")
                    comp_fn = require_handler("comparison_media")
                    cid = str(args["complaint_id"]).upper()
                    note = str(args["note"]).strip()
                    media_ids = list(args["media_ids"])
                    issue = get_issue(db, user, cid)
                    if issue.status not in {"NotResolved", "WorkInProgress"}:
                        raise HTTPException(409, "This complaint is already awaiting verification or completed.")
                    if not note or not media_ids:
                        raise HTTPException(422, "Provide a resolution summary and at least one verified after-photo.")
                    media = media_for(db, user, media_ids, "image/")
                    before, _ = comp_fn(db, issue)
                    if before:
                        import hashlib
                        from .db import Operation
                        for img in media:
                            digest = hashlib.sha256(f"repair:{issue.id}:{before.id}:{img.id}".encode()).hexdigest()
                            saved = db.get(Operation, (user.id, "vlm:" + digest[:32]))
                            if not saved or saved.fingerprint != digest or not saved.result.get("passed"):
                                raise HTTPException(409, f"Run verify_repair_images for {img.id} on {cid} before submitting.")
                    if not (state.get("tool_command") or (user_confirmed and last_repair.get("ready")
                            and last_repair.get("id") == cid and last_repair.get("photos") == media_ids
                            and last_repair.get("summary") == note)):
                        pending_repair = {"id": cid, "photos": media_ids, "summary": note, "ready": True}
                        tool_approval = tool_approval or proposed_action(name, args)
                        value = {
                            "status": "confirmation_required",
                            "complaint_id": cid,
                            "media_ids": media_ids,
                            "note": note,
                            "message": "Evidence is verified. Ask the administrator to confirm before submitting for citizen/community verification. Final closure still requires citizen or community verification.",
                        }
                    else:
                        res = apply_fn(cid, Action(action="resolve", approved=True, note=note, media_ids=media_ids),
                                       _tool_request(req, call_id, user.id), db, user)
                        pending_repair = None
                        value = {**res, "message": f"Repair submitted for {cid}. It is now awaiting verification by the reporter or an authorized community verifier."}
                        track_item(slim(issue_json(db, get_issue(db, user, cid))))
                elif name == "escalate_complaint":
                    if user.role != "admin":
                        raise HTTPException(403, "This action is unavailable for your account.")
                    apply_fn = require_handler("apply_action")
                    cid = str(args["complaint_id"]).upper()
                    value = apply_fn(cid, Action(action="escalate", approved=True, note=str(args["reason"])),
                                     _tool_request(req, call_id, user.id), db, user)
                    track_item(slim(issue_json(db, get_issue(db, user, cid))))
                elif name == "return_unchecked_repair":
                    if user.role != "admin":
                        raise HTTPException(403, "This action is unavailable for your account.")
                    unchecked_fn = require_handler("unchecked_repair")
                    from .services import audit as _audit, transition as _transition
                    cid = str(args["complaint_id"]).upper()
                    issue = get_issue(db, user, cid, True)
                    event = unchecked_fn(db, issue)
                    if not event or (args.get("event_id") is not None and event.id != int(args["event_id"])):
                        raise HTTPException(409, "This repair is no longer eligible for return.")
                    approval.resume(db, "resolution", str(event.id), "dispute")
                    _audit(db, user, "unchecked_repair_returned", issue.id, event_id=event.id,
                           summary=issue.resolution, evidence=event.evidence_ids)
                    issue.resolution = None
                    _transition(db, user, issue, event.previous,
                                "The department reopened this complaint because the repair photos did not have a verified match.")
                    value = {"complaint_id": issue.id, "status": issue.status}
                    track_item(slim(issue_json(db, issue)))
                elif name == "add_follow_up_evidence":
                    if user.role != "citizen":
                        raise HTTPException(403, "This action is unavailable for your account.")
                    apply_fn = require_handler("apply_action")
                    cid = str(args["complaint_id"]).upper()
                    value = apply_fn(cid, Action(action="evidence", approved=True, media_ids=list(args["media_ids"]),
                                                 note=str(args.get("note") or "")),
                                     _tool_request(req, call_id, user.id), db, user)
                elif name == "confirm_repair":
                    if user.role != "citizen":
                        raise HTTPException(403, "This action is unavailable for your account.")
                    cid = str(args["complaint_id"]).upper()
                    issue = get_issue(db, user, cid)
                    if issue.status != "AdminVerified":
                        raise HTTPException(409, "This complaint is not awaiting verification.")
                    apply_fn = require_handler("apply_action")
                    value = apply_fn(cid, Action(action="confirm", approved=True, note=args.get("note") or "Confirmed in chat.",
                                                 media_ids=args.get("media_ids", [])),
                                     _tool_request(req, call_id, user.id), db, user)
                    track_item(slim(issue_json(db, get_issue(db, user, cid))))
                elif name == "dispute_repair":
                    if user.role != "citizen":
                        raise HTTPException(403, "This action is unavailable for your account.")
                    cid = str(args["complaint_id"]).upper()
                    issue = get_issue(db, user, cid)
                    if issue.status != "AdminVerified":
                        raise HTTPException(409, "This complaint is not awaiting verification.")
                    apply_fn = require_handler("apply_action")
                    value = apply_fn(cid, Action(action="dispute", approved=True, note=args["reason"],
                                                 media_ids=args.get("media_ids", [])),
                                     _tool_request(req, call_id, user.id), db, user)
                    track_item(slim(issue_json(db, get_issue(db, user, cid))))
                elif name == "request_community_verification":
                    if user.role != "citizen":
                        raise HTTPException(403, "This action is unavailable for your account.")
                    apply_fn = require_handler("apply_action")
                    cid = str(args["complaint_id"]).upper()
                    value = apply_fn(cid, Action(action="community", approved=True),
                                     _tool_request(req, call_id, user.id), db, user)
                elif name == "submit_community_verification":
                    if user.role != "citizen":
                        raise HTTPException(403, "This action is unavailable for your account.")
                    inv_id = str(args["invitation_id"])
                    verify_fn = require_handler("submit_verification")
                    value = await verify_fn(inv_id, CommunityResponse(
                        outcome=args["outcome"], feedback=args["feedback"], media_ids=args["media_ids"], approved=True,
                    ), _tool_request(req, call_id, user.id), db, user)
                elif name == "publish_public_pin":
                    if user.role != "citizen":
                        raise HTTPException(403, "This action is unavailable for your account.")
                    from .services import audit as _audit
                    cid = str(args["complaint_id"]).upper()
                    lat, lng = float(args["lat"]), float(args["lng"])
                    issue = get_issue(db, user, cid, write=True)
                    if not can_publish_pin(db, user, issue):
                        raise HTTPException(403, "Only the original reporter can publish this map pin.")
                    if not in_south_india(lat, lng):
                        raise HTTPException(422, "Select a location inside the South India service area.")
                    issue.lat, issue.lng, issue.public = lat, lng, True
                    issue.updated_at = now()
                    _audit(db, user, "public_pin_updated", issue.id)
                    value = {"complaint_id": issue.id, "public": True, "lat": lat, "lng": lng}
                elif name == "mark_notifications_read":
                    count = 0
                    for row in db.scalars(select(Notification).where(Notification.user_id == user.id, Notification.read.is_(False))):
                        row.read = True
                        count += 1
                    value = {"marked_read": count}
                else:
                    raise ValueError("Invalid tool arguments")
            except HTTPException as exc:
                value = {"error": exc.detail}
            except (ValueError, TypeError, KeyError, AttributeError):
                value = {"error": "The tool request was invalid."}
            output.append({"role": "tool", "tool_call_id": call_id,
                           "content": json.dumps(value, default=str)})
        return {"messages": [*state["messages"], *output],
                "calls": remaining, "iterations": state["iterations"] + (not remaining),
                "tool_items": collected_items, "pending_repair": pending_repair, "tool_approval": tool_approval}

    def tool_node(name):
        async def run(state):
            return await execute(state, name)
        return run

    def next_tool(state):
        if state.get("calls"):
            call = state["calls"][0]
            function = call.get("function") if isinstance(call, dict) else None
            name = function.get("name") if isinstance(function, dict) else None
            return name if isinstance(name, str) and name in TOOL_SCHEMAS else "invalid_tool"
        return "planner"

    graph = StateGraph(State)
    for step in (preprocess, classify, intake, context, planner):
        graph.add_node(step.__name__, step)
    graph.add_edge(START, "preprocess")
    graph.add_edge("preprocess", "classify")
    graph.add_conditional_edges("classify", choose, {"intake": "intake", "context": "context"})
    graph.add_edge("intake", END)
    graph.add_edge("context", "planner")
    tool_nodes = {name: name for name in (*TOOL_SCHEMAS, "invalid_tool")}
    graph.add_conditional_edges("planner", lambda state: next_tool(state) if state.get("calls") else END,
                                tool_nodes | {END: END})
    for name in tool_nodes:
        graph.add_node(name, tool_node(name))
        graph.add_conditional_edges(name, next_tool, tool_nodes | {"planner": "planner"})
    return graph.compile()


def slim(issue):
    return {key: issue[key] for key in ("id", "title", "status", "location", "department", "priority")}


def message(role, text, **data):
    return {"role": role, "text": text, "at": now().isoformat(), **data}


def persist_response(db, user, convo, text, response, media_ids=(), restart=False):
    db.add(convo)
    parent = provenance(db, user, "message", "user-provided", "text", {"text": text, "media_ids": list(media_ids)})
    key = provenance(db, user, "response", "AI-generated", "text", response, parent=parent)
    if isinstance(convo, ChatThread) and not convo.title:
        convo.title = " ".join(text.split())[:80] or "Shared evidence"
    user_message = message("user", text, media_ids=list(media_ids), content_id=parent, restart=restart)
    # A location-only draft update is form state, not a chat message.
    entries = [user_message] if text or media_ids or restart else []
    convo.messages = [*convo.messages, *entries, message("assistant", **response, content_id=key)]
    return convo.messages[-1]
