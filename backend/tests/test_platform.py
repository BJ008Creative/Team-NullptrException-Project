import asyncio
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from cryptography.fernet import Fernet
from pydantic import ValidationError
from sqlalchemy import select

from backend import agent, providers
from backend.db import Audit, ProviderSetting, Report, Session, WorkflowCheckpoint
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
    place = {"label": "Synthetic Cedar Junction", "lat": 40.72, "lng": -73.98}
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


def test_human_resolution_and_dispute(client, login):
    login("citizen")
    key = report(client, {"label": "Synthetic Willow Intersection", "lat": None, "lng": None}, with_image=True)
    login("roads")
    assert act(client, key, "resolve", "Resurfaced the street").status_code == 422
    assert act(client, key, "resolve", "Resurfaced and patched the street", [photo(client)]).json()["status"] == "AdminVerified"
    assert act(client, key, "confirm").status_code == 403
    login("citizen")
    data = client.get(f"/api/complaints/{key}").json()
    assert any(e["kind"] == "resolution" for e in data["evidence"])
    assessment = client.get(f"/api/complaints/{key}/comparison").json()
    assert assessment["comparison"] == "inconclusive" and assessment["requires_human_review"]
    assert act(client, key, "dispute").status_code == 422
    assert act(client, key, "dispute", "The other lane remains damaged.").json()["status"] == "NotResolved"
    login("roads")
    assert act(client, key, "resolve", "Patched the second lane", [photo(client)]).status_code == 200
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
    assert "reporter" not in str(answer["items"]).lower()


def test_provider_validation_secret_and_fallback(client, login, monkeypatch):
    login("roads")
    assert client.put("/api/developer/routes/asr", json={"provider": "groq", "model": providers.GROQ_TEXT}).status_code == 422
    mock_key = "synthetic-key-for-tests-only"
    assert client.put("/api/developer/credentials/jev", json={"key": mock_key}).status_code == 403
    with TestClient(app, base_url="https://testserver") as secure:
        assert secure.post("/api/auth/login", json={"email":"roads@civicdesk.test", "password":"SyntheticPassword2026"}).status_code == 200
        assert secure.put("/api/developer/credentials/jev", json={"key": mock_key}).status_code == 200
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
    assert "lookup limit" in result["text"] and len(calls) == agent.LIMIT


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
