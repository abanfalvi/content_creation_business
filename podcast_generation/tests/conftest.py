"""Test setup: an isolated project root and no real credentials.

PODCAST_HOME must be set before the package is imported, because `settings` reads it once.
"""
import os
import tempfile

HOME = tempfile.mkdtemp(prefix="podcast_test_")
os.environ["PODCAST_HOME"] = HOME
for key in ("POSTGRES_URI", "OPIK_API_KEY", "OPIK_WORKSPACE"):
    os.environ.pop(key, None)
os.environ["OPIK_TRACK_DISABLE"] = "true"
for key in ("OPENROUTER_API_KEY", "DATALAB_API_KEY"):
    os.environ[key] = "test"
os.environ["CHAT_CONTEXT_WINDOW"] = "100000"  # no model-list lookup over the network
os.environ["CHROMA_HOST"] = ""  # the test home's own folder, no Chroma server
os.environ["ENVIRONMENT"] = "pytest"  # background jobs run in the call that queues them (Huey's immediate mode)

import io  # noqa: E402
import time  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pypdf import PdfWriter  # noqa: E402


def make_pdf(pages: int = 3) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=72, height=72)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def no_title_model(monkeypatch):
    """Naming a chat or an episode is one LLM call: no test may reach the network for it unless it supplies its own model."""
    from podcast_generation.services import chat

    def refuse():
        raise RuntimeError("the title model is not available in tests")

    monkeypatch.setattr(chat, "build_title_model", refuse)


@pytest.fixture(autouse=True)
def no_grounding_judge(monkeypatch):
    """The chat guardrail's decision-model call is network too: tests stub it unless they supply their own judge."""

    from podcast_generation.agents.qa_chat import guardrail

    monkeypatch.setattr(guardrail, "_grounded_probability", lambda judged: None)


@pytest.fixture(autouse=True)
def no_injection_judge(monkeypatch):
    """The ingestion injection check is a decision-model call too: tests rule the text safe unless they supply their own verdict."""
    from podcast_generation.book_preprocessing import injection_check

    monkeypatch.setattr(injection_check, "safe_probability", lambda title, text, part: 0.99)


@pytest.fixture()
def client(tmp_path):
    """A test client with a fresh database and one notebook, whose id is `client.nb`."""
    from podcast_generation.api.main import app
    from podcast_generation.services import db

    with TestClient(app) as c:
        db.init(tmp_path / "app.db")  # fresh records for every test
        c.nb = c.post("/api/notebooks", json={"title": "Test notebook"}).json()["id"]
        yield c


def nb_url(client, path: str) -> str:
    """URL of a notebook-scoped endpoint of the client's notebook, e.g. nb_url(client, "sources")."""
    return f"/api/notebooks/{client.nb}/{path}"


def wait_for(fn, timeout: float = 10.0, interval: float = 0.05):
    """Poll `fn` until it returns something truthy."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("timed out waiting for condition")
