import os
import tempfile
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

TEMP = tempfile.TemporaryDirectory(prefix="civicdesk-tests-")
os.environ["APP_MODE"] = "demo"
os.environ["DATABASE_URL"] = os.environ.get("CIVIC_TEST_DATABASE_URL", "sqlite:///" + str(Path(TEMP.name) / "test.sqlite"))
os.environ["MEDIA_DIRECTORY"] = str(Path(TEMP.name) / "media")
os.environ["SETTINGS_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
for key in ("GROQ_API_KEY", "AI_GATEWAY_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY", "TYPESAFE_API_KEY"):
    os.environ[key] = ""

from fastapi.testclient import TestClient
from backend.db import Base, Session, engine
from backend.main import app
from backend.seed import create_demo, reference_data

PASSWORD = "SyntheticPassword2026"


@pytest.fixture(scope="session", autouse=True)
def database():
    # A PostgreSQL test URL must point to an empty, dedicated test database.
    from sqlalchemy import inspect
    assert not inspect(engine).get_table_names(), "Use a fresh database for tests"
    Base.metadata.create_all(engine)
    with Session.begin() as db:
        reference_data(db)
        create_demo(db, PASSWORD)
    yield
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def login(client):
    def authenticate(account):
        client.cookies.clear()
        response = client.post("/api/auth/login", json={"email": f"{account}@civicdesk.test", "password": PASSWORD})
        assert response.status_code == 200, response.text
        return response.json()
    return authenticate
