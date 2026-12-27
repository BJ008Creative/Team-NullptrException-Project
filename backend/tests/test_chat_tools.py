"""Exercise every model tool through the chat API with controlled provider replies."""

import json
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from backend import agent, approval, providers
from backend.db import Complaint, Notification, Report, Reporter, Session, User, Verification, now
from backend.seed import fixture_image
from backend.services import attach, resolution_event, transition

TOOLS = {item["function"]["name"]: item["function"] for item in agent.ALL_TOOLS}
ADMIN = {name for name, spec in TOOLS.items() if spec["description"].startswith("[Admin only]")}
REVIEW = {"compare_repair_images", "return_unchecked_repair", "confirm_repair", "dispute_repair",
          "request_community_verification", "submit_community_verification"}
PHOTOS = {"verify_repair_images", "submit_resolution", "list_attached_media", "add_follow_up_evidence",
          "confirm_repair", "submit_community_verification"}
COMPLAINTS = [
    ("roads", "Potholes blocking a bicycle lane"),
    ("lighting", "Streetlamp dark near the bus shelter"),
    ("sanitation", "Uncollected rubbish outside a market"),
    ("drainage", "A blocked storm drain is flooding the lane"),
    ("parks", "A broken swing in a public park"),
]


def upload_photo(client, repaired=False):
    response = client.post("/api/media", files={"file": ("evidence.png", fixture_image(repaired), "image/png")})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def user_id(db, account):
    return db.scalar(select(User.id).where(User.email == f"{account}@civicdesk.test"))


def setup_tool(client, login, name):
    category, title = COMPLAINTS[list(TOOLS).index(name) % len(COMPLAINTS)]
    account = category if name in ADMIN else "volunteer" if name == "submit_community_verification" else "citizen"
    key = "CV-" + uuid4().hex[:8].upper()
    location = f"Tool test {key} Bengaluru"
    login("citizen")
    original = upload_photo(client) if name == "return_unchecked_repair" else None
    login(account)
    photo = upload_photo(client, repaired=True) if name in PHOTOS | {"return_unchecked_repair"} else None
    with Session.begin() as db:
        reporter = user_id(db, "citizen")
        actor = db.get(User, user_id(db, account))
        issue = Complaint(id=key, title=title, description=title, location=location,
                          department_id=category, category=category, priority=45,
                          lat=40.72 if name == "request_community_verification" else 12.97,
                          lng=-73.98 if name == "request_community_verification" else 77.59,
                          public=name == "get_public_issues")
        db.add(issue)
        db.flush()
        db.add(Reporter(complaint_id=key, user_id=reporter))
        db.add(Report(complaint_id=key, user_id=reporter, original=title, details={}))
        db.add(Notification(user_id=actor.id, complaint_id=key, message="New repair update", dedupe=key))
        if name == "find_cross_department_work":
            issue.department_id = "roads" if category != "roads" else "lighting"
            issue.category = issue.department_id
            issue.status = "WorkInProgress"
        if name in REVIEW:
            if original:
                from backend.db import Media
                attach(db, issue, [db.get(Media, original)], "original")
                refs = attach(db, issue, [db.get(Media, photo)], "resolution")
            else:
                refs = []
            issue.resolution = "The department completed the repair."
            transition(db, actor, issue, "AdminVerified", "Repair inspection ready.", refs)
            approval.start(db, "resolution", str(resolution_event(db, issue).id))
        invitation = None
        if name == "submit_community_verification":
            invitation = Verification(complaint_id=key, citizen_id=actor.id, expires_at=now() + timedelta(hours=2))
            db.add(invitation)
            db.flush()
        args = {
            "id": key, "complaint_id": key, "area": location, "query": "How are repair photos verified?",
            "media_id": photo, "media_ids": [photo], "note": "The crew repaired the issue.",
            "reason": "The issue is affecting access.", "feedback": "I inspected the repaired area.",
            "outcome": "fixed", "invitation_id": invitation.id if invitation else None,
            "lat": 12.97, "lng": 77.59, "focus": key,
        }
        spec = TOOLS[name]
        params = {field: args[field] for field in spec["parameters"]["required"]}
        if name == "get_queue":
            params = {"area": location, "category": category, "limit": 1}
        if name == "confirm_repair":
            params["media_ids"] = [photo]
        if name == "get_public_issues":
            params["focus"] = key
    return key, title, photo, params


def checked_turn(client, path, message):
    response = client.post(path, json={"text": message})
    assert response.is_success, response.text
    return response.json()


@pytest.mark.parametrize("name", TOOLS)
@pytest.mark.parametrize("scenario", ["valid", "malformed-json", "wrong-shape", "unknown-argument", "invalid-value"])
def test_chat_tool_node(client, login, monkeypatch, name, scenario):
    if scenario == "valid":
        key, complaint, photo, params = setup_tool(client, login, name)
        raw = json.dumps(params)
    else:
        login("roads" if name in ADMIN else "citizen")
        key, complaint, photo = None, COMPLAINTS[list(TOOLS).index(name) % len(COMPLAINTS)][1], None
        fields = TOOLS[name]["parameters"]["properties"]
        invalid = {next(iter(fields)): None} if fields else {"unexpected": 1}
        raw = {"malformed-json": "{", "wrong-shape": "[]", "unknown-argument": '{"unexpected":1}',
               "invalid-value": json.dumps(invalid)}[scenario]

    results = []
    original_graph = agent.create_graph

    def checked_graph(*args, **kwargs):
        graph = original_graph(*args, **kwargs)
        assert set(TOOLS) <= graph.get_graph().nodes.keys()
        return graph

    async def planner(cap, **kwargs):
        if cap == "vision":
            raise providers.ProviderError("configuration_required", True)
        if cap == "jev":
            return providers.Result(providers.Decision(intent="unrelated_or_unsupported", category="unknown",
                                                       urgency="normal").model_dump(), "test", "test")
        assert {tool["function"]["name"] for tool in kwargs["tools"]} == set(TOOLS)
        if kwargs["messages"][-1]["role"] == "tool":
            results.append(json.loads(kwargs["messages"][-1]["content"]))
            return providers.Result({"content": "I checked the requested record."}, "test", "test")
        return providers.Result({"tool_calls": [{"id": "tool-under-test", "type": "function",
                                                "function": {"name": name, "arguments": raw}}]}, "test", "test")

    async def compare(*args):
        return {"comparison": "resolved", "confidence": .99, "observations": ["Site restored."], "limitations": []}

    monkeypatch.setattr(agent, "create_graph", checked_graph)
    monkeypatch.setattr(providers, "run", planner)
    monkeypatch.setattr(providers, "compare", compare)
    thread = "/api/chat?thread=" + client.post("/api/chat/threads").json()["id"]
    message = f"Please assist with this specific request about {complaint}." + (f" Attachment reference {photo}." if photo else "")
    if scenario == "valid" and name == "list_attached_media":
        reply = client.post(thread, json={"text": message, "media_ids": [photo]})
        assert reply.is_success, reply.text
        reply = reply.json()
    else:
        reply = checked_turn(client, thread, message)
    if scenario != "valid":
        assert results == [{"error": "The tool request was invalid."}]
        return
    if name in agent.MUTATING_TOOLS:
        assert reply["tool_approval"]["name"] == name
        result = checked_turn(client, thread, "Yes, please")
        assert "completed" in result["text"].lower(), result
    elif name == "submit_resolution":
        assert reply["tool_approval"]["name"] == "submit_resolution"
        result = checked_turn(client, thread, "Yes, please")
        assert "awaiting verification" in result["text"]
    else:
        assert results and not (isinstance(results[0], dict) and "error" in results[0]), results
        if name == "verify_repair_images":
            assert results[0]["manual"]  # A no-original case must ask for human review.
    with Session() as db:
        issue = db.get(Complaint, key)
        expected = {"start_work": "WorkInProgress", "submit_resolution": "AdminVerified",
                    "confirm_repair": "Completed", "submit_community_verification": "Completed",
                    "dispute_repair": "NotResolved", "return_unchecked_repair": "NotResolved"}
        if name in expected:
            assert issue.status == expected[name]
        elif name == "publish_public_pin":
            assert issue.public and issue.lat == 12.97 and issue.lng == 77.59
        elif name == "mark_notifications_read":
            assert db.scalar(select(Notification).where(Notification.dedupe == key)).read
        elif name == "escalate_complaint":
            assert issue.priority == 55
        elif name == "request_community_verification":
            assert issue.verification_state == "awaiting_community"
