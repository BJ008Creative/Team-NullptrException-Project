import asyncio
import json
import re
from pathlib import Path
from typing import TypedDict

from fastapi import HTTPException
from langgraph.graph import END, START, StateGraph
from sqlalchemy import select

from . import approval, providers
from .db import ChatThread, Complaint, Content, Draft, Policy, now
from .schemas import Chat
from .services import (
    DEPARTMENTS, config, cross_department, get_issue, issue_json, media_for, provenance,
    query_queue, tokens,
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


def definition(name, summary, fields=None, required=()):
    return {"type": "function", "function": {"name": name, "description": summary, "parameters": {
        "type": "object", "properties": {field: {"type": "string"} for field in (fields or ())},
        "required": list(required), "additionalProperties": False,
    }}}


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


def create_graph(db, user, conversation):
    settings = config(db)

    async def preprocess(state):
        request = state["request"]
        pending = None if request.restart else conversation.pending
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
        request = state["request"]
        continuing = state["pending"] and (request.place or request.media_ids or request.text_only)
        evidence_first = not state["text"] and (request.place or request.media_ids)
        if user.role == "citizen" and (state["decision"]["intent"] == "civic_complaint" or continuing or evidence_first):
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
        prompt += "\nReply in the language of the latest user message. Use only English or an Indian language. Use English when unclear. Keep replies brief and plain, without Markdown. Users can approve a preview with a natural reply like yes or approve or reply fixed, still broken, or request community verification with a complaint ID. Never direct them to buttons or request coordinates. Do not claim the submission service is down or promise a later alert without a tool result. Routing: " + json.dumps(state["decision"])
        if intent == "cross_department_query":
            prompt += "\nAsk for a street or area if it is missing. Otherwise look up ongoing work with the tool before answering."
        if state.get("work_area"):
            prompt += "\nThe latest user message supplies the area you asked for. Use it in find_cross_department_work."
        if passages:
            prompt += "\nPrototype policy excerpts: " + json.dumps(passages)
        recent = [] if state["request"].restart else conversation.messages[-10:]
        start = max((i for i, message in enumerate(recent) if message.get("restart")), default=0)
        history = [{"role": m["role"], "content": m["text"]} for m in recent[start:]]
        return {"messages": [{"role": "system", "content": prompt}, *history,
                             {"role": "user", "content": state["text"]}], "context": passages, "iterations": 0}

    def available(state):
        intent = state["decision"]["intent"]
        if intent == "cross_department_query" and user.role == "admin":
            return [definition("find_cross_department_work", "Find ongoing work in a specific street or area.",
                               ("area", "category"), ("area",))]
        if intent.startswith("complaint_"):
            return [definition("get_complaint", "Read a permitted complaint by ID.", ("id",), ("id",)),
                    definition("get_queue", "List the most relevant permitted complaints.")]
        return []

    async def planner(state):
        tools = available(state)
        intent = state["decision"]["intent"]
        maxed = state["iterations"] >= LIMIT
        if maxed:
            return {"calls": [], "result": {"text": "I reached the lookup limit. Ask about one complaint or area at a time."}}
        if intent == "general_question" and not state["context"] and not providers.configured(db, "conversation"):
            return {"calls": [], "result": {"text": "The prototype policy does not cover that question."}}
        try:
            result = await providers.run("planner" if tools else "conversation", messages=state["messages"], tools=tools)
            msg = result.value
            calls = (msg.get("tool_calls") or [])[:3] if tools else []
            if calls:
                return {"calls": calls, "messages": [*state["messages"], {"role": "assistant", "content": msg.get("content"),
                                                                        "tool_calls": calls}]}
            answer = msg.get("content") or "I couldn’t answer that request."
            if re.search(r"^(?:i(?:'m| am| will|'ll) |let me |one moment[, ]*)?(?:fetch(?:ing)?|check(?:ing)?|retriev(?:e|ing)|look(?:ing)? up|please wait)\b", answer.strip(), re.I) and len(answer) < 180 and "?" not in answer:
                raise HTTPException(503, "I couldn't finish that lookup. Please retry or choose another model in Settings.")
            result = {"text": answer, "sources": state["context"]}
            if intent == "cross_department_query" and not state["iterations"] and not state.get("work_area") and "?" in answer:
                result["needs"] = "work_area"
            return {"calls": [], "result": result}
        except providers.ProviderError as exc:
            if exc.category != "configuration_required":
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
            if tools:
                match = ID_PATTERN.search(state["text"])
                if tools[0]["function"]["name"] == "find_cross_department_work":
                    place = re.search(r"\b(?:in|on|near|at)\s+([^?.!]+)", state["text"], re.I)
                    area = state.get("work_area") or (place[1] if place else "")
                    if not area:
                        return {"calls": [], "result": {"text": "Which street or area should I check?", "needs": "work_area"}}
                    args = {"area": area, "category": None if state["decision"]["category"] == "unknown" else state["decision"]["category"]}
                    name = "find_cross_department_work"
                else:
                    name, args = ("get_complaint", {"id": match[0]}) if match else ("get_queue", {})
                return {"calls": [{"id": "local-lookup", "function": {"name": name, "arguments": json.dumps(args)}}]}
            if state["context"]:
                answer = "\n\n".join(f'{p["text"]} [{p["section"]}]' for p in state["context"])
            elif intent == "casual_conversation":
                answer = "Hi! I can help you report a civic issue, check a complaint, or answer questions about JanSetu."
            else:
                answer = "The conversation provider is unavailable. I can still help with civic reports and prototype policy questions."
            return {"calls": [], "result": {"text": answer, "sources": state["context"]}}

    def execute(state):
        names = {tool["function"]["name"] for tool in available(state)}
        output = []
        for item in state["calls"]:
            try:
                function = item["function"]
                name, args = function["name"], json.loads(function["arguments"])
                if name not in names or not isinstance(args, dict):
                    raise ValueError("Tool unavailable")
                if name == "get_complaint" and set(args) == {"id"} and isinstance(args["id"], str):
                    value = slim(issue_json(db, get_issue(db, user, args["id"])))
                elif name == "get_queue" and not args:
                    value = [slim(issue_json(db, issue)) for issue in db.scalars(
                        query_queue(db, user).order_by(Complaint.priority.desc(), Complaint.created_at).limit(6))]
                elif name == "find_cross_department_work" and set(args) <= {"area", "category"} and isinstance(args.get("area"), str):
                    value = cross_department(db, user, args["area"], args.get("category"))
                else:
                    raise ValueError("Invalid tool arguments")
            except HTTPException as exc:
                value = {"error": exc.detail}
            except (ValueError, TypeError, KeyError):
                value = {"error": "The tool request was invalid."}
            output.append({"role": "tool", "tool_call_id": item.get("id", "invalid"),
                           "content": json.dumps(value, default=str)})
        return {"messages": [*state["messages"], *output], "iterations": state["iterations"] + 1}

    graph = StateGraph(State)
    for func in (preprocess, classify, intake, context, planner, execute):
        graph.add_node(func.__name__, func)
    graph.add_edge(START, "preprocess")
    graph.add_edge("preprocess", "classify")
    graph.add_conditional_edges("classify", choose, {"intake": "intake", "context": "context"})
    graph.add_edge("intake", END)
    graph.add_edge("context", "planner")
    graph.add_conditional_edges("planner", lambda state: "execute" if state.get("calls") else END)
    graph.add_edge("execute", "planner")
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
