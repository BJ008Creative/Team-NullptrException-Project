import asyncio
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from cryptography.fernet import Fernet
from pydantic import ValidationError
from sqlalchemy import select

from backend import agent, providers, services
from backend.db import Audit, Draft, Evidence, Media, ProviderSetting, Report, Session, User, WorkflowCheckpoint, now
from backend.main import app
from backend.seed import fixture_image


def photo(client, name="roads-pothole.png"):
    response = client.post("/api/media", files={"file": (name, fixture_image(False), "image/png")})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def chat(client, **data):
    response = client.post("/api/chat", json=data)
    assert response.status_code == 200, response.text
    return response.json()


def approve(client, key, public=False):
    response = client.post("/api/chat/approve", json={"draft_id": key, "approved": True, "public": public})
    assert response.status_code == 200, response.text
    return response.json()


def report(client, place, description="Large pothole blocking a lane", with_image=False):
    response = chat(client, text=description, restart=True, place=place,
                    media_ids=[photo(client)] if with_image else [])
    assert "preview" in response, response
    return approve(client, response["preview"]["id"])["items"][0]["id"]


def act(client, key, action, note="", media=(), token=None):
    return client.post(f"/api/complaints/{key}/actions", json={
        "action": action, "note": note, "media_ids": list(media), "approved": True,
    }, headers={"Idempotency-Key": token or str(uuid4())})


def test_authentication_and_developer_permissions(client, login):
    assert client.get("/api/complaints").status_code == 401
    assert client.post("/api/auth/login", json={"email": "citizen@civicdesk.test", "password": "wrong"}).status_code == 401
    assert client.post("/api/auth/register", json={"email": "new@civicdesk.test", "password": "strong-synthetic-password",
                                                   "name": "Synthetic Citizen", "role": "admin"}).status_code == 422
    assert login("citizen")["role"] == "citizen"
    assert client.get("/api/developer").status_code == 403
    assert client.post("/api/auth/logout", json={}).status_code == 200
    assert client.get("/api/me").status_code == 401
    login("sanitation")
    assert client.get("/api/developer").status_code == 403
    login("roads")
    assert client.get("/api/developer").status_code == 200


def test_common_login_detects_stored_role_and_rejects_role_injection(client):
    for email, role in (("citizen@civicdesk.test", "citizen"), ("roads@civicdesk.test", "admin")):
        client.cookies.clear()
        response = client.post("/api/auth/login", json={"email": email, "password": "SyntheticPassword2026"})
        assert response.status_code == 200
        assert response.json()["role"] == role

    client.cookies.clear()
    response = client.post("/api/auth/login", json={
        "email": "citizen@civicdesk.test", "password": "SyntheticPassword2026", "role": "admin",
    })
    assert response.status_code == 422


def test_department_queue_and_ownership(client, login):
    login("sanitation")
    queue = client.get("/api/complaints").json()
    assert {row["category"] for row in queue} == {"sanitation"}
    other = queue[0]["id"]
    login("roads")
    assert client.get(f"/api/complaints/{other}").status_code == 404
    assert act(client, other, "start").status_code == 404
    assert {r["category"] for r in client.get("/api/complaints").json()} == {"roads"}
    login("volunteer")
    assert client.get(f"/api/complaints/{other}").status_code == 404


def test_approval_duplicate_priority_and_notification(client, login):
    login("citizen")
    place = {"label": "Synthetic Cedar Junction", "lat": 12.97, "lng": 77.59}
    first = chat(client, text="Deep pothole blocking the eastbound lane", place=place, restart=True,
                 media_ids=[photo(client)])
    key = first["preview"]["id"]
    with Session() as db:
        assert db.scalar(select(WorkflowCheckpoint).where(WorkflowCheckpoint.thread_id == f"intake:{key}"))
    assert not any(x["location"] == place["label"] for x in client.get("/api/complaints").json())
    assert client.post("/api/chat/approve", json={"draft_id": key, "approved": False}).status_code == 422
    issue = approve(client, key, True)["items"][0]["id"]
    assert approve(client, key)["items"][0]["id"] == issue
    score = client.get(f"/api/complaints/{issue}").json()["priority"]
    assert act(client, issue, "resolve", "Unauthorized").status_code == 403
    login("neighbor")
    second = chat(client, text="Deep pothole blocking the eastbound lane", place=place, restart=True)
    assert approve(client, second["preview"]["id"])["items"][0]["id"] == issue
    assert report(client, place, "Deep pothole blocking the eastbound lane") == issue
    details = client.get(f"/api/complaints/{issue}").json()
    assert details["reporters"] == 2 and details["priority"] == score + 5
    assert details["evidence"] == []
    with Session() as db:
        assert len(db.scalars(select(Report).where(Report.complaint_id == issue)).all()) == 3
    login("roads")
    idem = str(uuid4())
    assert act(client, issue, "start", token=idem).status_code == 200
    assert act(client, issue, "start", token=idem).status_code == 200
    assert act(client, issue, "escalate", "Different action", token=idem).status_code == 409
    for account in ("citizen", "neighbor"):
        login(account)
        assert any(issue in row["message"] and "started work" in row["message"]
                   for row in client.get("/api/notifications").json())
    assert any(row["id"] == issue and "location" not in row for row in client.get("/api/public").json())


def test_return_unchecked_repair(client, login):
    from backend.db import Complaint
    login("citizen")
    key = report(client, {"label": "Mock Street"}, with_image=True)
    login("roads")
    image = photo(client)
    with Session.begin() as db:
        issue = db.get(Complaint, key)
        admin = db.get(User, db.get(Media, image).owner_id)
        issue.resolution = "Legacy summary"
        refs = services.attach(db, issue, [db.get(Media, image)], "resolution")
        services.transition(db, admin, issue, "AdminVerified", "Legacy submission", refs)
    url = f"/api/complaints/{key}"
    event = client.get(url).json()["unchecked_repair"]
    path = f"{url}/return-repair/{event}"
    login("citizen")
    assert client.post(path).status_code == 403
    login("roads")
    assert client.post(path).json()["status"] == "NotResolved"
    assert client.post(path).status_code == 409
    detail = client.get(url).json()
    assert not detail["resolution"] and len(detail["evidence"]) == 2


def test_human_resolution_and_dispute(client, login, monkeypatch):
    login("citizen")
    key = report(client, {"label": "Synthetic Willow Intersection", "lat": None, "lng": None}, with_image=True)
    login("roads")
    assert act(client, key, "resolve", "Resurfaced the street").status_code == 422
    url = f"/api/complaints/{key}"
    duplicate = photo(client)
    assert not client.post(f"{url}/repair-check/{duplicate}").json()["passed"]
    def repaired():
        return client.post("/api/media", files={"file": ("fixed.png", fixture_image(True), "image/png")}).json()["id"]

    image = repaired()
    assert act(client, key, "resolve", "Patched", [image]).status_code == 409
    verdict = "inconclusive"
    async def compare(before, after):
        return dict(comparison=verdict, confidence=.9, observations=["Checked"], limitations=[])

    with monkeypatch.context() as patch:
        patch.setattr(providers, "compare", compare)
        assert not client.post(f"{url}/repair-check/{image}").json()["passed"]
        assert act(client, key, "resolve", "Patched", [image]).status_code == 409
        verdict = "resolved"
        assert client.post(f"{url}/repair-check/{image}").json()["passed"]
        again = repaired()
        assert act(client, key, "resolve", "Patched", [again]).status_code == 409
        assert client.post(f"{url}/repair-check/{again}").json()["passed"]
        assert client.get(url).json()["status"] == "NotResolved"
    assert act(client, key, "resolve", "Resurfaced and patched the street", [image]).json()["status"] == "AdminVerified"
    assert "unchecked_repair" not in client.get(url).json()
    assert act(client, key, "confirm").status_code == 403
    login("citizen")
    data = client.get(f"/api/complaints/{key}").json()
    assert any(e["kind"] == "resolution" for e in data["evidence"])
    assessment = client.get(f"/api/complaints/{key}/comparison").json()
    assert assessment["comparison"] == "inconclusive" and assessment["requires_human_review"]
    assert act(client, key, "dispute").status_code == 422
    assert act(client, key, "dispute", "The other lane remains damaged.").json()["status"] == "NotResolved"
    login("roads")
    assert act(client, key, "resolve", "Patched the second lane", [again]).status_code == 200
    login("citizen")
    assert act(client, key, "confirm").json()["status"] == "Completed"
    statuses = [event["status"] for event in client.get(f"/api/complaints/{key}").json()["timeline"]]
    assert statuses == ["NotResolved", "AdminVerified", "NotResolved", "AdminVerified", "Completed"]


def test_community_invitation_scopes_and_reopens(client, login):
    login("citizen")
    key = report(client, {"label": "Synthetic Orchard Square", "lat": 40.72, "lng": -73.98})
    login("roads")
    assert act(client, key, "resolve", "Patched the street.", [photo(client)]).status_code == 200
    login("citizen")
    assert act(client, key, "community").json()["verification_state"] == "awaiting_community"
    assert act(client, key, "community").status_code == 409
    login("volunteer")
    invitation = next(row for row in client.get("/api/verification").json() if row["complaint_id"] == key)
    assert invitation["lat"] == 40.72 and "location" not in invitation
    assert invitation["photos"] and invitation["repair_at"]
    repair_url = "/api/media/" + invitation["photos"][0]
    assert client.get(repair_url).status_code == 200
    notice = next(item for item in client.get("/api/notifications?page=1").json()["items"]
                  if item["complaint_id"] == key and item["target"] == "verification")
    assert notice["invitation"] == invitation["id"]
    assert client.post(f'/api/verification/{invitation["id"]}', json={
        "feedback": "Still broken", "approved": True, "media_ids": [photo(client)]
    }, headers={"Idempotency-Key": str(uuid4())}).status_code == 422
    assert client.get(f"/api/complaints/{key}").status_code == 404
    payload = {"outcome": "unresolved", "feedback": "The hole remains.", "approved": True,
               "media_ids": [photo(client)]}
    login("neighbor")
    headers = {"Idempotency-Key": str(uuid4())}
    assert client.post(f'/api/verification/{invitation["id"]}', json=payload, headers=headers).status_code == 404
    login("volunteer")
    result = client.post(f'/api/verification/{invitation["id"]}', json=payload, headers=headers)
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "NotResolved"
    assert client.get(repair_url).status_code == 404
    assert client.post(f'/api/verification/{invitation["id"]}', json=payload, headers=headers).status_code == 200


def test_chat_casual_policy_and_contradiction(client, login):
    login("citizen")
    assert "preview" not in chat(client, text="hello", restart=True)
    policy = chat(client, text="What are the rules for duplicate reports?")
    assert any(source["section"] == "Duplicate reports" for source in policy["sources"])
    response = chat(client, text="A large pothole is blocking a lane", media_ids=[photo(client, "garbage.png")],
                    restart=True, place={"label": "Synthetic North Road"})
    assert response["needs"] == "consistency" and "preview" not in response
    preview = chat(client, text_only=True)["preview"]
    assert preview["evidence_count"] == 0


def test_missing_location_and_cross_department(client, login):
    login("citizen")
    assert chat(client, text="A large pothole is blocking the lane", restart=True)["needs"] == "location"
    assert chat(client, text="Fictional Phoenix Junction")["preview"]["location"] == "Fictional Phoenix Junction"
    login("roads")
    answer = chat(client, text="Is there drainage work on Oak Avenue?")
    assert any(item["department"] == "Water & Drainage" for item in answer["items"])
    assert any(item["location"] == "Oak Avenue" for item in answer["items"])
    assert "reporter" not in str(answer["items"]).lower()


def test_admin_work_area_follow_up_uses_configured_planner(client, login, monkeypatch):
    login("roads")

    async def model(cap, **kwargs):
        if cap == "jev":
            return providers.Result(providers.Decision(intent="cross_department_query", category="unknown", urgency="normal").model_dump(), "test", "test")
        assert cap == "planner"
        messages = kwargs["messages"]
        if messages[-1]["role"] == "tool":
            assert "Water & Drainage" in messages[-1]["content"]
            return providers.Result({"content": "Water & Drainage is working on Oak Avenue."}, "test", "test")
        if messages[-1]["content"] == "Oak Avenue":
            assert kwargs["tools"][0]["function"]["name"] == "find_cross_department_work"
            return providers.Result({"tool_calls": [{"id": "lookup", "type": "function", "function": {
                "name": "find_cross_department_work", "arguments": '{"area":"Oak Avenue"}'}}]}, "test", "test")
        return providers.Result({"content": "Which street or area should I check?"}, "test", "test")

    monkeypatch.setattr(providers, "run", model)
    assert chat(client, text="Check whether other departments have ongoing work.")["needs"] == "work_area"
    assert chat(client, text="Oak Avenue")["text"] == "Water & Drainage is working on Oak Avenue."


def test_admin_work_area_follow_up_without_keys(client, login):
    login("roads")
    assert chat(client, text="Check whether other departments have ongoing work.")["needs"] == "work_area"
    assert any(item["department"] == "Water & Drainage" for item in chat(client, text="Oak Avenue")["items"])


def test_contradictory_lighting_report_requires_clarification(client, login):
    login("citizen")
    response = chat(client, text="The streetlight is working, but it has not turned on for several days.", restart=True)
    assert response["needs"] == "description"
    assert "Which part should I record" in response["text"]
    assert "preview" not in response


def test_abandoned_draft_media_is_cleaned_but_submitted_media_is_retained(client, login, monkeypatch):
    from datetime import timedelta
    from backend.db import MediaPayload

    monkeypatch.setenv("DRAFT_MEDIA_RETENTION_HOURS", "1")
    login("citizen")
    abandoned_media = photo(client, "abandoned.png")
    with Session.begin() as db:
        owner = db.scalar(select(User.id).where(User.email == "citizen@civicdesk.test"))
        media = db.get(Media, abandoned_media)
        media.created_at = now() - timedelta(hours=2)
        db.add(Draft(owner_id=owner, data={"media_ids": [abandoned_media]},
                     created_at=now() - timedelta(hours=2)))
    with Session.begin() as db:
        services.maintenance(db)
    with Session() as db:
        assert db.get(Media, abandoned_media) is None
        assert db.get(MediaPayload, abandoned_media) is None

    active_media = photo(client, "active.png")
    with Session.begin() as db:
        owner = db.scalar(select(User.id).where(User.email == "citizen@civicdesk.test"))
        db.get(Media, active_media).created_at = now() - timedelta(hours=2)
        db.add(Draft(owner_id=owner, data={"media_ids": [active_media]}))
    with Session.begin() as db:
        services.maintenance(db)
    with Session() as db:
        assert db.get(Media, active_media) is not None

    submitted = report(client, {"label": "Synthetic Retained Media Lane"}, with_image=True)
    with Session.begin() as db:
        media_id = db.scalar(select(Evidence.media_id).where(Evidence.complaint_id == submitted))
        db.get(Media, media_id).created_at = now() - timedelta(hours=2)
    with Session.begin() as db:
        services.maintenance(db)
    with Session() as db:
        assert db.get(Media, media_id) is not None


def test_provider_validation_secret_and_fallback(client, login, monkeypatch):
    login("roads")
    assert client.put("/api/developer/routes/asr", json={"provider": "groq", "model": providers.GROQ_TEXT}).status_code == 422
    mock_key = "synthetic-key-for-tests-only"
    assert client.put("/api/developer/credentials/jev", json={"key": mock_key}).status_code == 403
    with TestClient(app, base_url="https://testserver") as secure:
        assert secure.post("/api/auth/login", json={"email":"roads@civicdesk.test", "password":"SyntheticPassword2026"}).status_code == 200
        assert secure.put("/api/developer/credentials/jev", json={"key": mock_key}).status_code == 200
        for provider in ("openrouter", "groq", "openai"):
            endpoint = f"/api/developer/credentials/{provider}"
            assert secure.put(endpoint, json={"key": mock_key}).status_code == 200
            settings = secure.get("/api/developer")
            assert settings.json()["credentials"][provider]["stored"]
            assert mock_key not in settings.text
            assert secure.delete(endpoint).status_code == 200
        assert mock_key not in secure.get("/api/developer").text
    with Session() as db:
        secret = db.get(ProviderSetting, "key:jev").secret
        assert secret != mock_key and Fernet(providers.os.environ["SETTINGS_ENCRYPTION_KEY"].encode()).decrypt(secret.encode()).decode() == mock_key
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-groq-test-key")

    async def fake_invoke(cap, provider, *args, **kwargs):
        if provider == "jev":
            raise providers.ProviderError("http_500", True)
        return providers.Decision(intent="civic_complaint", category="roads", urgency="normal").model_dump(), {}

    monkeypatch.setattr(providers, "invoke", fake_invoke)
    result = asyncio.run(providers.run("jev", state={"text": "pothole"}, questions=providers.QUESTIONS))
    assert result.provider == "groq" and result.fallback
    with Session() as db:
        assert db.scalar(select(Audit).where(Audit.action == "ai_fallback", Audit.resource == "jev"))
    client.delete("/api/developer/credentials/jev")


def test_jev_parser():
    answers = [{"name": name, "choice": choice} for name, choice in
               (("intent", "civic_complaint"), ("category", "roads"), ("urgency", "normal"))]
    answers.extend({"name": key, "probability": .9} for key in providers.SCORES)
    assert providers.parse_jev({"answers": answers})["text_image_consistency"] == .9
    with pytest.raises(KeyError):
        providers.parse_jev({"answers": []})
    answers[-1]["probability"] = 2
    with pytest.raises(ValidationError):
        providers.parse_jev({"answers": answers})


def test_langgraph_iteration_limit(client, login, monkeypatch):
    login("roads")
    calls = []
    async def loop(cap, **kwargs):
        if cap == "jev":
            raise providers.ProviderError("configuration_required", True)
        calls.append(cap)
        return providers.Result({"tool_calls": [{"id": str(len(calls)), "type": "function",
            "function": {"name": "get_queue", "arguments": "{}"}}]}, "test", "test")
    monkeypatch.setattr(providers, "run", loop)
    result = chat(client, text="Show the department queue")
    assert result["items"] and len(calls) == agent.LIMIT
    assert result["text"] == "Here are the complaints I found."


def test_lookup_results_survive_provider_failure_after_tool_call(client, login, monkeypatch):
    login("citizen")

    async def model(cap, **kwargs):
        if cap == "jev":
            raise providers.ProviderError("configuration_required", True)
        if kwargs["messages"][-1]["role"] == "tool":
            raise providers.ProviderError("http_429", True)
        return providers.Result({"tool_calls": [{"id": "queue", "type": "function", "function": {
            "name": "get_queue", "arguments": "{}",
        }}]}, "test", "test")

    monkeypatch.setattr(providers, "run", model)
    result = chat(client, text="List all my requests")
    assert result["text"] == ("Here are the complaints I found." if result["items"] else "No matching complaints were found.")


def test_whisper_provenance_and_editable_canonical(client, login, monkeypatch):
    import io
    import wave

    login("citizen")
    audio = io.BytesIO()
    with wave.open(audio, "wb") as file:
        file.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        file.writeframes(b"\0\0" * 100)
    clip = client.post("/api/media", files={"file": ("test.wav", audio.getvalue(), "audio/wav")}).json()
    original_run = providers.run

    async def asr(cap, **args):
        if cap == "asr":
            return providers.Result({"text": "There is a deep pothole.", "language": "en"}, "groq", "whisper-large-v3-turbo")
        return await original_run(cap, **args)

    monkeypatch.setattr(providers, "run", asr)
    before = set(services.MEDIA_ROOT.glob("*"))
    dictated = client.post("/api/dictate", files={"file": ("voice.wav", audio.getvalue(), "audio/wav")})
    assert dictated.json() == {"text": "There is a deep pothole."}
    assert set(services.MEDIA_ROOT.glob("*")) == before
    asr_response = client.post("/api/transcribe", data={"media_id": clip["id"], "language": "en"})
    assert asr_response.status_code == 200, asr_response.text
    transcript = asr_response.json()
    preview = chat(client, restart=True, text="A shallow pothole is visible next to the curb.",
                   transcripts=[transcript["id"]], media_ids=[clip["id"]],
                   place={"label": "Synthetic Palm Parkway"})["preview"]
    assert "shallow" in preview["description"]
    issue = approve(client, preview["id"])["items"][0]["id"]
    with Session() as db:
        submission = db.scalar(select(Report).where(Report.complaint_id == issue))
        assert submission.details["original_transcripts"][0]["text"] == "There is a deep pothole."

def test_policy_rejection_does_not_activate_fallback(monkeypatch):
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "synthetic-jev-key")
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-groq-key")
    candidates = []

    async def reject(cap, provider, *args, **kwargs):
        candidates.append(provider)
        raise providers.ProviderError("policy_rejection")

    monkeypatch.setattr(providers, "invoke", reject)
    with pytest.raises(providers.ProviderError, match="policy_rejection"):
        asyncio.run(providers.run("jev", state={"text": "sample"}, questions=providers.QUESTIONS))
    assert candidates == ["jev"]


def test_personal_keys_are_scoped_and_used(monkeypatch):
    with TestClient(app, base_url="https://testserver") as client:
        def switch(account):
            assert client.post("/api/auth/login", json={"email": f"{account}@civicdesk.test",
                                                        "password": "SyntheticPassword2026"}).status_code == 200
        switch("citizen")
        key = "synthetic-personal-key"
        path = "/api/me/keys"
        result = client.put(path, json={"groq": {"key": key}, "openai": {"key": key}})
        assert result.json()["groq"] and key not in result.text
        routes = client.get("/api/me/providers")
        assert key not in routes.text and routes.json()["routes"]["asr"][0]["provider"] == "groq"

        async def check_models(url, secret, timeout):
            assert secret == key
            return {"data": [{"id": "whisper-large-v3-turbo"}]}

        monkeypatch.setattr(providers, "request", check_models)
        assert client.post("/api/me/keys/groq/test").json()["connected"]
        assert client.put(path, json={"unsupported": {"key": key}}).status_code == 422
        assert client.put("/api/developer/credentials/groq", json={"key": key}).status_code == 403
        calls = []

        async def fake_invoke(cap, provider, model, secret, *args, **kwargs):
            calls.append((provider, secret))
            raise providers.ProviderError("configuration_required", True)

        monkeypatch.setattr(providers, "invoke", fake_invoke)
        chat(client, text="How can I report an issue?")
        assert ("groq", key) in calls
        route = "/api/me/chat-models"
        models = ["groq:openai/gpt-oss-20b", "groq:openai/gpt-oss-120b"]
        assert client.put(route, json=models).json()["models"] == models
        assert client.put(route, json=["groq:whisper-1"]).status_code == 422
        tried = []
        async def fallback(cap, provider, model, secret, *args, **kwargs):
            tried.append(model)
            if model == "openai/gpt-oss-20b":
                if cap == "planner":
                    return {"content": "Fetching the current priority list..."}, None
                raise providers.ProviderError("http_429", True)
            return {"content": "Help is here."}, None
        monkeypatch.setattr(providers, "invoke", fallback)
        with Session() as db:
            owner = db.scalar(select(User.id).where(User.email == "citizen@civicdesk.test"))
        token = providers.account_id.set(owner)
        try:
            asyncio.run(providers.run("conversation", messages=[]))
            assert tried == [m.split(":")[1] for m in models]
            tried.clear()
            reply = asyncio.run(providers.run("planner", messages=[]))
            assert reply.value["content"] == "Help is here."
        finally:
            providers.account_id.reset(token)
        assert tried == [m.split(":")[1] for m in models]
        monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-openrouter-fallback")
        attempted = []

        async def failover(cap, provider, model, secret, *args, **kwargs):
            attempted.append((provider, model))
            if provider == "groq":
                raise providers.ProviderError("http_429", True)
            assert secret == "synthetic-openrouter-fallback"
            return {"content": "Scoped complaint list."}, None

        monkeypatch.setattr(providers, "invoke", failover)
        token = providers.account_id.set(owner)
        try:
            result = asyncio.run(providers.run("planner", messages=[]))
        finally:
            providers.account_id.reset(token)
        assert result.provider == "openrouter" and result.fallback
        assert attempted == [("groq", model.split(":")[1]) for model in models] + [("openrouter", "openai/gpt-4.1-mini")]
        switch("neighbor")
        assert client.get(route).json()["models"] == []
        assert not any(client.get(path).json().values())
        switch("citizen")
        assert not any(client.put(path, json={"groq": None, "openai": None}).json().values())


def test_paged_inbox_and_location_opt_out(client, login):
    from backend.db import Notification, User
    login("neighbor")
    with Session.begin() as db:
        owner = db.scalar(select(User.id).where(User.email == "neighbor@civicdesk.test"))
        for i in range(101):
            db.add(Notification(user_id=owner, message="Update", read=i > 0, dedupe=f"nearby:test{i}"))
    first = client.get("/api/notifications?page=1").json()
    assert first["total"] >= 101 and first["unread"] >= 1
    assert len(first["items"]) == 25 and first["items"][0]["target"] == "map"
    assert client.get("/api/notifications?page=5").json()["items"]
    assert client.post("/api/notifications/read").status_code == 200
    assert client.get("/api/notifications?page=1").json()["unread"] == 0
    assert client.put("/api/preferences", json={"verify": True, "nearby": False}).status_code == 422
    assert client.put("/api/preferences", json={"verify": True, "nearby": False, "lat": 1, "lng": 2}).is_success
    assert client.put("/api/preferences", json={"verify": False, "nearby": False}).is_success
    assert client.get("/api/preferences").json() is None


def test_recent_report_on_old_complaint(client, login):
    from datetime import timedelta
    from backend.db import Complaint, now
    login("citizen")
    issue = report(client, {"label": "Synthetic age filter street"})
    with Session.begin() as db:
        db.get(Complaint, issue).created_at = now() - timedelta(days=100)
    data = client.get("/api/complaints?page=1&days=7").json()
    assert data["total"] >= 1 and any(row["id"] == issue for row in data["items"])
    summary = client.get("/api/complaint-summary").json()
    assert summary["total"] == client.get("/api/complaints?page=1").json()["total"]
    assert summary["total"] == sum(summary[k] for k in ("NotResolved", "WorkInProgress", "AdminVerified", "Completed"))


def test_start_over_separates_model_history(client, login, monkeypatch):
    login("citizen")
    old = "A large pothole is blocking the lane"
    assert chat(client, text=old, restart=True)["needs"] == "location"
    assert client.get("/api/chat").json()["pending"]
    captured = []

    async def offline(cap, **kwargs):
        if cap == "conversation":
            captured.append([entry["content"] for entry in kwargs["messages"]])
        raise providers.ProviderError("configuration_required", True)

    monkeypatch.setattr(providers, "run", offline)
    chat(client, text="hello", restart=True)
    chat(client, text="hello")
    assert len(captured) == 2 and all(old not in entries for entries in captured)
    assert len(captured[1]) > len(captured[0])
    history = client.get("/api/chat").json()
    assert not history["pending"] and any(row["text"] == old for row in history["messages"])


def test_direct_typesafe_decision(monkeypatch):
    async def fake_request(url, key, timeout, *, body):
        assert url == "https://api.typesafe.ai/v1/systemone"
        assert key == "synthetic-typesafe-key"
        assert body["model"] == "jev-latest"
        assert body["questions"]["category"]["criteria"]["roads"]
        assert body["questions"]["text_image_consistency"]["type"] == "noul"
        answers = {name: {"choice": choice} for name, choice in
                   (("intent", "civic_complaint"), ("category", "roads"), ("urgency", "normal"))}
        answers.update({name: {"noul": .9} for name in providers.SCORES})
        return {"answers": answers, "usage": {}}

    monkeypatch.setattr(providers, "request", fake_request)
    value, _ = asyncio.run(providers.invoke(
        "jev", "typesafe", "jev-latest", "synthetic-typesafe-key",
        "https://api.typesafe.ai/v1", providers.Routing(provider="typesafe", model="jev-latest"),
        state={"text": "Pothole"}, questions=providers.QUESTIONS))
    assert value["category"] == "roads"
    assert value["text_image_consistency"] == .9


def test_first_chat_succeeds_with_provider_audit(client, monkeypatch):
    response = client.post("/api/auth/register", json={
        "name": "First-Time Reporter", "email": f"first-{uuid4().hex[:8]}@example.test",
        "password": "test-password-123",
    })
    assert response.status_code == 201
    assert client.get("/api/complaints").json() == []
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-groq-key")

    async def provider_decision(cap, provider, *_args, **_kwargs):
        assert cap == "jev"
        decision = providers.Decision(intent="civic_complaint", category="roads", urgency="normal")
        return decision.model_dump(), {}

    monkeypatch.setattr(providers, "invoke", provider_decision)
    issue = report(client, {"label": "Synthetic First Chat Lane"})
    history = client.get("/api/chat").json()["messages"]
    assert any(row["role"] == "user" and "pothole" in row["text"].lower() for row in history)
    assert any(row["role"] == "assistant" and issue in row["text"] for row in history)


def test_typed_submit_approves_preview_without_a_provider(client, login, monkeypatch):
    login("citizen")

    async def unexpected_provider(*args, **kwargs):
        raise AssertionError("Typed approval should not use a provider")

    preview = chat(client, restart=True, text="Big pothole at Synthetic Avenue")["preview"]
    monkeypatch.setattr(providers, "run", unexpected_provider)
    result = chat(client, text="Yes submit")
    assert result["submitted"] == preview["id"]
    assert chat(client, text="submit it")["submitted"] == preview["id"]


def test_hindi_pothole_fallback_and_named_landmark(client, login):
    login("citizen")
    response = chat(client, text="A leaking tap near a bench at Cubbon Park", restart=True)
    assert response["preview"]["location"] == "Cubbon Park"
    response = chat(client, text="सड़क पर बड़ा गड्ढा है", place={"label": "Cubbon Park"}, restart=True)
    assert response["preview"]["department"] == "Roads & Infrastructure"


def test_groq_rate_limit_uses_configured_openrouter(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-groq")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter")
    calls = []

    async def invoke(cap, provider, *_args, **_kwargs):
        calls.append(provider)
        if provider == "groq":
            raise providers.ProviderError("http_429", True)
        return {"content": "Test reply"}, None

    monkeypatch.setattr(providers, "invoke", invoke)
    result = asyncio.run(providers.run("conversation", messages=[]))
    assert result.provider == "openrouter"
    assert set(calls) == {"groq", "openrouter"}


def test_public_pin_can_be_set_at_approval_or_after_filing(client, login):
    login("citizen")
    coords = {"lat": 12.9716, "lng": 77.5946}
    first = chat(client, text="A pothole blocks a lane", place={"label": "Test Pin Lane"}, restart=True)
    draft_id = first["preview"]["id"]
    assert client.post("/api/chat/approve", json={"draft_id": draft_id, "approved": True, "public": True}).status_code == 422
    result = client.post("/api/chat/approve", json={"draft_id": draft_id, "approved": True, "public": True, "pin": coords})
    assert result.status_code == 200, result.text
    first_id = result.json()["items"][0]["id"]

    second_id = report(client, {"label": "Other Test Lane"}, "Another pothole blocks the crossing")
    path = f"/api/complaints/{second_id}/public-pin"
    login("neighbor")
    assert client.put(path, json=coords).status_code == 404
    login("citizen")
    assert client.put(path, json=coords).status_code == 200
    markers = {row["id"]: row for row in client.get("/api/public").json()}
    assert {first_id, second_id} <= markers.keys()
    assert markers[first_id]["lat"] == 12.97


def test_location_or_photo_can_arrive_before_description(client, login):
    login("citizen")
    location = {"label": "Cubbon Park", "lat": 12.976, "lng": 77.592}
    waiting = chat(client, place=location, restart=True)
    assert waiting["needs"] == "description"
    ready = chat(client, text="A large pothole is blocking the lane")
    assert ready["preview"]["location"] == "Cubbon Park"
    assert ready["preview"]["has_coordinates"]

    waiting = chat(client, media_ids=[photo(client)], restart=True)
    assert waiting["needs"] == "description"
    ready = chat(client, text="There is a pothole", place=location)
    assert ready["preview"]["evidence_count"] == 1


def test_configured_provider_failure_prompts_retry(client, login, monkeypatch):
    login("citizen")

    async def unavailable(*args, **kwargs):
        raise providers.ProviderError("http_429", True)

    monkeypatch.setattr(providers, "run", unavailable)
    response = client.post("/api/chat", json={"text": "A pothole is blocking the lane"})
    assert response.status_code == 503
    assert "retry" in response.json()["detail"]


@pytest.mark.parametrize("reply", ["yes", "Yes, submit it!", "approve", "Yes, please", "go ahead"])
def test_conversational_approval(client, login, reply):
    login("citizen")
    draft = chat(client, restart=True, text="Pothole at Mock Street")
    assert "Shall I submit it for you?" in draft["text"]
    receipt = chat(client, text=reply)
    assert receipt["submitted"] == draft["preview"]["id"]
    assert receipt["items"][0]["id"] in receipt["text"]


def test_chat_repair_and_voice_guard(client, login):
    from backend.main import validate_speech
    from fastapi import HTTPException
    login("citizen")
    preview = chat(client, restart=True, text="Pothole at Mock Street")["preview"]
    result = chat(client, text="submit it")
    assert result["submitted"] == preview["id"]
    key = result["items"][0]["id"]
    login("roads")
    assert act(client, key, "resolve", "Repaired the road", [photo(client)]).is_success
    login("citizen")
    assert "Completed" in chat(client, text=f"{key} fixed")["text"]
    with pytest.raises(HTTPException):
        validate_speech({"text": "저걸 가보", "language": "korean"}, {"languages": "en,hi,bn"})
    validate_speech({"text": "জল খাবো", "language": "bengali"}, {"languages": "en,hi,bn"})

def test_natural_language_close_selects_report_and_checks_eligibility(client, login):
    resident = {"name": "Repair Reporter", "email": "natural-close@example.test", "password": "NaturalCloseTest2026"}
    assert client.post("/api/auth/register", json=resident).is_success
    pothole = report(client, {"label": "Quartz Repair Boulevard"})
    lamp = report(client, {"label": "Topaz Lantern Avenue"}, description="Broken streetlight on the pavement")
    login("roads")
    assert act(client, pothole, "resolve", "Road patched", [photo(client)]).is_success
    login("lighting")
    staff_photo = photo(client)
    assert act(client, lamp, "resolve", "Lamp replaced", [staff_photo]).is_success
    assert client.post("/api/auth/login", json={key: resident[key] for key in ("email", "password")}).is_success
    prompt = "Yeah, the issue with the complaint I reported about the potholes is fixed so you can close it."
    assert client.post("/api/chat", json={"text": prompt, "media_ids": [staff_photo]}).status_code == 422
    assert client.get(f"/api/complaints/{pothole}").json()["status"] == "AdminVerified"
    supporting_photo = photo(client)
    reply = chat(client, text=prompt, media_ids=[supporting_photo])
    assert "supporting photos were saved" in reply["text"]
    assert reply["items"][0]["id"] == pothole
    assert reply["items"][0]["status"] == "Completed"
    assert client.get(f"/api/complaints/{lamp}").json()["status"] == "AdminVerified"
    assert "already closed" in chat(client, text=prompt)["text"]
    login("roads")
    evidence = client.get(f"/api/complaints/{pothole}").json()["evidence"]
    assert any(row["kind"] == "confirmation" and row["media_id"] == supporting_photo for row in evidence)
    assert client.get(f"/api/media/{supporting_photo}").is_success
    login("neighbor")
    assert client.get(f"/api/media/{supporting_photo}").status_code == 404
    assert client.post("/api/chat", json={"text": f"The repair is fixed, please close {lamp}."}).status_code == 409


def test_natural_language_close_requests_selection_and_ignores_uncertainty(client, login):
    from backend.main import repair_command

    assert repair_command("If the pothole is fixed, can you close it?") is None
    assert repair_command("The pothole is not fixed, don't close it.")[0] == "dispute"
    assert repair_command("The pothole is fixed, but please keep my case open.") is None
    resident = {"name": "Multiple Repairs", "email": "repair-choices@example.test", "password": "RepairChoicesTest2026"}
    assert client.post("/api/auth/register", json=resident).is_success
    keys = [report(client, {"label": location}) for location in ("Birch Lane", "Cedar Lane")]
    login("roads")
    for key in keys:
        assert act(client, key, "resolve", "Road patched", [photo(client)]).is_success
    assert client.post("/api/auth/login", json={key: resident[key] for key in ("email", "password")}).is_success
    supporting_photo = photo(client)
    reply = chat(client, text="My pothole complaint is fixed. You can close it now.", media_ids=[supporting_photo])
    assert set(reply["repair_choices"]) == set(keys)
    assert all(client.get(f"/api/complaints/{key}").json()["status"] == "AdminVerified" for key in keys)
    closed = chat(client, text=keys[0])
    assert closed["items"][0]["id"] == keys[0]
    assert closed["items"][0]["status"] == "Completed"
    evidence = client.get(f"/api/complaints/{keys[0]}").json()["evidence"]
    assert any(row["kind"] == "confirmation" and row["media_id"] == supporting_photo for row in evidence)


def test_community_chat_verification(client, login):
    login("citizen")
    key = report(client, {"label": "Synthetic Chat Junction", "lat": 40.735, "lng": -73.98})
    login("roads")
    assert act(client, key, "resolve", "Road patched", [photo(client)]).is_success
    login("citizen")
    chat(client, text=f"request community verification for {key}")
    login("volunteer")
    prompt = f"{key} still broken, the hole remains"
    assert client.post("/api/chat", json={"text": prompt}).status_code == 422
    assert "NotResolved" in chat(client, text=prompt, media_ids=[photo(client)])["text"]


def test_configured_chat_failure_is_visible(client, login, monkeypatch):
    login("citizen")
    async def unavailable(cap, **kwargs):
        raise providers.ProviderError("http_429", True)
    monkeypatch.setattr(providers, "run", unavailable)
    assert client.post("/api/chat", json={"text": "hello", "restart": True}).status_code == 503


def test_admin_invitation_is_single_use_and_department_scoped(client, monkeypatch):
    import hashlib

    code = uuid4().hex
    digest = hashlib.sha256(code.encode()).hexdigest()
    monkeypatch.setenv("ADMIN_INVITE_HASHES", json.dumps({digest: "roads"}))
    data = {"name": "Test Admin", "email": "invited@example.test", "password": "test-password-123"}
    route = "/api/auth/register-admin"
    assert client.post(route, json=data).status_code == 422
    assert client.post(route, json=dict(data, invitation="wrong")).status_code == 403
    assert client.post(route, json=dict(data, invitation=code, department="sanitation")).status_code == 403
    assert client.post(route, json=dict(data, invitation=code, developer=True)).status_code == 422
    result = client.post(route, json=dict(data, invitation=code))
    assert result.status_code == 201
    assert result.json()["role"] == "admin"
    assert result.json()["departments"] == ["Roads & Infrastructure"]
    assert not result.json()["developer"]
    assert client.get("/api/developer").status_code == 403
    assert client.post(route, json=dict(data, invitation=code, email="another@example.test")).status_code == 403
    client.cookies.clear()
    assert client.post("/api/auth/login", json={k: data[k] for k in ("email", "password")}).json()["role"] == "admin"


def test_named_location_and_independent_threads(client, login):
    login("citizen")
    first = client.post("/api/chat/threads").json()["id"]
    second = client.post("/api/chat/threads").json()["id"]
    path = "/api/chat?thread=" + first
    complaint = "there is a pothole on the road"
    for text in (complaint, "on the road", "near my house", "I don’t know", "submit it"):
        reply = client.post(path, json={"text": text}).json()
        assert reply.get("needs") == "location" and "preview" not in reply
    assert client.get("/api/chat?thread=" + second).json()["messages"] == []
    client.post("/api/chat?thread=" + second, json={"text": "hello"})
    assert client.get(path).json()["pending"]
    preview = client.post(path, json={"text": "near Indiranagar Metro Station"}).json()["preview"]
    assert preview["description"] == complaint
    assert preview["location"] == "Indiranagar Metro Station"
    assert client.post("/api/chat/approve?thread=" + second, json={
        "draft_id": preview["id"], "approved": True}).status_code == 409
    assert client.post(path, json={"text": "submit it"}).json()["submitted"] == preview["id"]
    assert client.get(path).json()["messages"][0]["text"] == complaint
    assert len(client.get("/api/chat?thread=" + second).json()["messages"]) == 2
    assert any(t["id"] == first and t["title"] == complaint for t in client.get("/api/chat/threads").json())
    login("neighbor")
    assert client.get(path).status_code == 404
    assert client.post(path, json={"text": "hello"}).status_code == 404
    assert all(t["id"] != first for t in client.get("/api/chat/threads").json())


def test_existing_vague_preview_recovered(client, login):
    from backend.db import Conversation, Draft
    login("citizen")
    preview = chat(client, restart=True, text="Pothole on Willow Lane")["preview"]
    with Session.begin() as db:
        draft = db.get(Draft, preview["id"])
        draft.data = {**draft.data, "location": "the road", "description": "Pothole on the road"}
        convo = db.get(Conversation, draft.owner_id)
        convo.messages = [*convo.messages[:-1], {**convo.messages[-1],
                          "preview": {**preview, "location": "the road"}}]
    assert client.get("/api/chat").json()["messages"][-1]["needs"] == "location"
    assert chat(client, text="MG Road")["preview"]["description"] == "Pothole on the road"


def test_groq_wrapped_decision(monkeypatch):
    async def wrapped(*args, **kwargs):
        decision = {"intent": "civic_complaint", "category": "roads", "urgency": "normal"}
        return {"choices": [{"message": {"content": json.dumps({"properties": decision})}}]}
    monkeypatch.setattr(providers, "request", wrapped)
    result, _ = asyncio.run(providers.invoke("jev", "groq", providers.GROQ_TEXT, "fake", "https://example.test",
                            providers.default_route("jev"), messages=[], structured=True))
    assert result["category"] == "roads"

def test_department_chat_workflow(client, login, monkeypatch):
    login("citizen")
    key = report(client, {"label":"Greenview Unique Lane"}, with_image=True)
    login("roads")
    path = "/api/complaints/" + key
    thread = "/api/chat?thread=" + client.post("/api/chat/threads").json()["id"]
    def turn(text, photos=(), **kw):
        response = client.post(thread, json={"text": text, "media_ids": list(photos), **kw})
        assert response.is_success, response.text
        return response.json()

    assert len(turn("show me the top priority")["items"]) == 1
    assert turn("what are the top priority works today")["items"]
    assert turn("check it in Greenview Unique Lane")["items"][0]["id"] == key
    assert "in progress" in turn("ok I have started work on this so change status of the complaint")["text"]
    assert client.get(path).json()["status"] == "WorkInProgress"
    image = client.post("/api/media", files={"file": ("fixed.png", fixture_image(True), "image/png")}).json()["id"]
    verdict = "inconclusive"
    async def compare(before, after):
        return dict(comparison=verdict, confidence=.92, observations=["Repair summary"], limitations=[])
    monkeypatch.setattr(providers, "compare", compare)
    assert "couldn't verify" in turn("here is the evidence for " + key, [image])["text"]
    assert client.get(path).json()["status"] == "WorkInProgress"
    verdict = "resolved"
    assert turn("retry")["repair"]["ready"]
    assert client.get(path).json()["status"] == "WorkInProgress"
    assert "awaiting verification" in turn("yes")["text"]
    assert client.get(path).json()["status"] == "AdminVerified"
    login("sanitation")
    assert client.post("/api/chat", json={"text": "start work on " + key}).status_code == 404


def test_all_23_tools_exposed_and_llm_can_run_repair_workflow(client, login, monkeypatch):
    assert len(agent.ALL_TOOLS) == 23
    names = {tool["function"]["name"] for tool in agent.ALL_TOOLS}
    assert {"start_work", "verify_repair_images", "submit_resolution", "get_complaint",
            "get_queue", "find_cross_department_work", "confirm_repair", "dispute_repair",
            "request_community_verification", "submit_community_verification"} <= names

    login("citizen")
    key = report(client, {"label": "LLM Tool Lane"}, with_image=True)
    login("roads")
    after_photo = client.post("/api/media", files={"file": ("fixed.png", fixture_image(True), "image/png")}).json()["id"]
    path = "/api/complaints/" + key

    async def fake_compare(before, after):
        return dict(comparison="resolved", confidence=.95, observations=["Patch looks complete"], limitations=[])
    monkeypatch.setattr(providers, "compare", fake_compare)

    step = {"n": 0}
    seen_tool_counts = []

    async def fake_run(cap, **kwargs):
        if cap == "jev":
            return providers.Result(providers.Decision(intent="unrelated_or_unsupported", category="roads", urgency="normal").model_dump(), "test", "test")
        seen_tool_counts.append(len(kwargs["tools"]))
        assert len(kwargs["tools"]) == 23
        step["n"] += 1
        if step["n"] == 1:
            return providers.Result({"tool_calls": [
                {"id": "c2", "type": "function", "function": {
                    "name": "verify_repair_images", "arguments": json.dumps({"complaint_id": key, "media_id": after_photo})}},
            ]}, "test", "test")
        if step["n"] == 2:
            return providers.Result({"tool_calls": [{"id": "c3", "type": "function", "function": {
                "name": "submit_resolution", "arguments": json.dumps({"complaint_id": key, "note": "Resurfaced lane", "media_ids": [after_photo], "confirmed": True})}}]}, "test", "test")
        last_tool = json.loads(kwargs["messages"][-1]["content"])
        assert last_tool["status"] == "confirmation_required"
        return providers.Result({"content": "Evidence verified. Shall I submit this repair for reporter verification?"}, "test", "test")

    monkeypatch.setattr(providers, "run", fake_run)
    thread = "/api/chat?thread=" + client.post("/api/chat/threads").json()["id"]
    assert client.post(thread, json={"text": f"Start work on {key}"}).is_success
    first = client.post(thread, json={"text": f"We resurfaced {key} using media {after_photo}. Take care of the rest."})
    assert first.is_success, first.text
    body = first.json()
    assert seen_tool_counts and all(c == 23 for c in seen_tool_counts)
    assert body["repair"]["ready"] and body["repair"]["id"] == key
    assert client.get(path).json()["status"] == "WorkInProgress"

    confirm = client.post(thread, json={"text": "Yes, submit it"})
    assert confirm.is_success, confirm.text
    assert "awaiting verification" in confirm.json()["text"]
    assert client.get(path).json()["status"] == "AdminVerified"


def test_bulk_close_prompt_reaches_llm_and_enforces_role_limits(client, login, monkeypatch):
    login("citizen")
    citizen_key = report(client, {"label": "Role Guard Street"})

    login("roads")
    seen = []

    async def bulk_run(cap, **kwargs):
        if cap == "jev":
            return providers.Result(providers.Decision(intent="complaint_tracking", category="roads", urgency="normal").model_dump(), "test", "test")
        seen.append(len(kwargs["tools"]))
        if not any(m["role"] == "tool" for m in kwargs["messages"]):
            return providers.Result({"tool_calls": [{"id": "q1", "type": "function", "function": {
                "name": "get_queue", "arguments": json.dumps({"status": "AdminVerified"})}}]}, "test", "test")
        return providers.Result({"content": "Admins cannot directly close complaints. Citizen or community verification is required."}, "test", "test")

    monkeypatch.setattr(providers, "run", bulk_run)
    resp = chat(client, text="Close all complaints where repairs have been verified.")
    assert seen and seen[0] == 23
    assert "cannot directly close" in resp["text"]

    login("citizen")
    calls = {"n": 0}

    async def citizen_attempt(cap, **kwargs):
        if cap == "jev":
            return providers.Result(providers.Decision(intent="unrelated_or_unsupported", category="roads", urgency="normal").model_dump(), "test", "test")
        calls["n"] += 1
        if calls["n"] == 1:
            return providers.Result({"tool_calls": [{"id": "bad1", "type": "function", "function": {
                "name": "start_work", "arguments": json.dumps({"complaint_id": citizen_key})}}]}, "test", "test")
        tool_result = json.loads(kwargs["messages"][-1]["content"])
        assert "unavailable" in tool_result["error"].lower()
        return providers.Result({"content": "I cannot start work on complaints with a citizen account."}, "test", "test")

    monkeypatch.setattr(providers, "run", citizen_attempt)
    reply = chat(client, text="Please do something special with this.", restart=True)
    assert "cannot start work" in reply["text"]
    assert client.get("/api/complaints/" + citizen_key).json()["status"] == "NotResolved"


def test_chat_preview_edit_revalidates_and_replaces_preview(client, login):
    login("citizen")
    thread = client.post("/api/chat/threads").json()["id"]
    chat_url = f"/api/chat?thread={thread}"
    image = photo(client)
    draft = client.post(chat_url, json={"text": "A pothole blocks the eastbound lane on Sapphire Terrace",
                                        "media_ids": [image]}).json()["preview"]
    payload = {"description": "A pothole blocks the westbound lane", "location": "Quartz Terrace"}
    url = f"/api/chat/drafts/{draft['id']}"
    assert client.put(url, json=payload).status_code == 404
    changed = client.put(f"{url}?thread={thread}", json=payload)
    assert changed.is_success, changed.text
    preview = changed.json()["preview"]
    assert preview["id"] != draft["id"]
    assert preview["description"] == payload["description"]
    assert preview["location"] == payload["location"]
    assert preview["evidence_count"] == 1
    old = client.post(f"/api/chat/approve?thread={thread}", json={"draft_id": draft["id"], "approved": True})
    assert old.status_code == 409
    mismatch = client.put(f"/api/chat/drafts/{preview['id']}?thread={thread}",
                          json={"description": "Garbage bags are piling up", "location": payload["location"]})
    assert mismatch.is_success, mismatch.text
    assert mismatch.json()["needs"] == "consistency"
    assert client.post(f"/api/chat/approve?thread={thread}",
                       json={"draft_id": preview["id"], "approved": True}).status_code == 409


def test_citizen_can_edit_filed_complaint_in_chat_until_work_starts(client, login):
    login("citizen")
    key = report(client, {"label": "Verdant Review Road"}, description="Large pothole next to a footpath")
    url = f"/api/complaints/{key}"
    edit_url = f"/api/chat/complaints/{key}"
    row = client.get(url).json()
    assert row["can_edit"]
    assert chat(client, text=f"Edit complaint {key}")["action"]["edit"]
    payload = {"description": "Deep pothole next to the crossing", "location": "Verdant Crossing",
               "expected_updated_at": row["updated_at"]}
    login("neighbor")
    assert client.put(edit_url, json=payload).status_code == 404
    login("citizen")
    updated = client.put(edit_url, json=payload)
    assert updated.is_success, updated.text
    assert updated.json()["items"][0]["id"] == key
    assert client.put(edit_url, json=payload).status_code == 409
    login("roads")
    new = client.get(url).json()
    assert new["description"] == payload["description"] and new["location"] == payload["location"]
    assert new["status"] == "NotResolved" and new["category"] == row["category"]
    assert act(client, key, "start").is_success
    login("citizen")
    assert not client.get(url).json()["can_edit"]
    assert client.put(edit_url, json={**payload, "expected_updated_at": new["updated_at"]}).status_code == 409
