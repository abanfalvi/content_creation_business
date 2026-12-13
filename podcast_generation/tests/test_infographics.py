"""Infographics: the request checks, the background run with a scripted workflow, the stored image, the API and the cleanup."""
from typing import get_args

import pytest
from conftest import make_pdf, nb_url, wait_for
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda

from podcast_generation import data_store
from podcast_generation.agents.visual_specialists.infographic_workflow import infographic_gen
from podcast_generation.agents.visual_specialists.infographic_workflow import state as workflow_state
from podcast_generation.agents.visual_specialists.infographic_workflow.img_gen_tools import AspectRatio
from podcast_generation.services import db, infographic_creation, llm_usage, notebooks, sources
from podcast_generation.settings import project_path

PNG = b"\x89PNG\r\n\x1a\n" + b"fake image bytes"
SCORES = {dim: 4.5 for dim in infographic_gen.RUBRIC_DIMENSIONS}
BRIEF = {"title": "Focus Beats Busyness", "summary": "Depth earns more than hours.",
         "sections": [{"label": "Deep hours", "value": "4 a day", "detail": "The ceiling most people reach."}]}


class FakeWorkflow:
    """Stands in for the compiled graph: draws one file per pass in the tmp folder and streams the node updates."""

    def __init__(self, passes=1, scores=SCORES, fail_with=None, title="How Focus Beats Busyness"):
        self.passes, self.scores, self.fail_with, self.title = passes, scores, fail_with, title
        self.calls = []
        self.drawn = []

    def stream(self, state, config=None, stream_mode=None):
        self.calls.append({"state": state, "config": config, "stream_mode": stream_mode})
        if self.fail_with:
            raise self.fail_with
        yield {"brief_writing": {"brief": BRIEF}}
        yield {"prompt_contextualization": {"prompt_w_context": "a prompt", **({"title": self.title} if self.title else {})}}
        for n in range(1, self.passes + 1):
            path = f"{infographic_gen.INFOGRAPHIC_DIR}/fake_{len(self.drawn)}.png"
            project_path(path).parent.mkdir(parents=True, exist_ok=True)
            project_path(path).write_bytes(PNG)
            self.drawn.append(path)
            yield {"image_generation": {"img_path": path}}
            last = n == self.passes
            yield {"image_critic": {
                "status": "approved" if last else "needs_revision", "review_attempts": n,
                "rubric_scores": self.scores, "average_score": 4.5, "feedback": None if last else "fix it",
            }}


@pytest.fixture()
def workflow(monkeypatch):
    fake = FakeWorkflow()
    monkeypatch.setattr(infographic_gen, "get_image_gen_workflow", lambda: fake)
    return fake


def add_ready_source(client, monkeypatch, name="Deep_Work.pdf"):
    async def fake(*a, **k):
        return "ok"

    monkeypatch.setattr(sources, "preprocess_book", fake)
    client.post(nb_url(client, "sources"), files=[("files", (name, make_pdf(), "application/pdf"))])
    wait_for(lambda: all(s["status"] == "ready" for s in client.get(nb_url(client, "sources")).json()))


def start(client, **body):
    body.setdefault("source_slugs", ["deep_work"])
    return client.post(nb_url(client, "infographics"), json=body)


def finished(client, infographic_id):
    return wait_for(lambda: (r := client.get(f"/api/infographics/{infographic_id}").json())["status"] != "running" and r)


def insert_infographic(client, infographic_id="i1", status="done", img_path="", slugs=("deep_work",)):
    db.insert("infographics", {
        "id": infographic_id, "notebook_id": client.nb, "title": "T", "source_slugs": list(slugs), "status": status,
        "img_path": img_path, "aspect_ratio": "9:16", "created_at": 1.0,
    })


# --- the shapes -----------------------------------------------------------------------------

def test_every_offered_shape_is_one_the_generator_accepts():
    assert set(workflow_state.ASPECT_RATIOS) <= set(get_args(AspectRatio))
    assert workflow_state.DEFAULT_ASPECT_RATIO in workflow_state.ASPECT_RATIOS


# --- the request checks -----------------------------------------------------------------------

def test_a_request_needs_a_source(client):
    assert start(client, source_slugs=[]).status_code == 422


def test_an_unknown_source_is_refused(client):
    assert start(client, source_slugs=["nope"]).status_code == 404


def test_an_unknown_shape_is_refused(client, monkeypatch, workflow):
    add_ready_source(client, monkeypatch)
    response = start(client, aspect_ratio="4:3")
    assert response.status_code == 422
    assert "9:16" in response.json()["detail"]


def test_overlong_instructions_are_refused(client, monkeypatch, workflow):
    add_ready_source(client, monkeypatch)
    assert start(client, instructions="x" * (infographic_creation.MAX_INSTRUCTION_CHARS + 1)).status_code == 422


def test_a_source_from_another_notebook_is_refused(client, monkeypatch, workflow):
    add_ready_source(client, monkeypatch)
    other = client.post("/api/notebooks", json={"title": "Other"}).json()["id"]
    assert client.post(f"/api/notebooks/{other}/infographics", json={"source_slugs": ["deep_work"]}).status_code == 422


def test_a_source_that_is_still_processing_is_refused(client, monkeypatch, workflow):
    add_ready_source(client, monkeypatch)
    db.update("sources", "slug", "deep_work", status="processing")
    refused = start(client)
    assert refused.status_code == 409 and "has not finished processing" in refused.json()["detail"]


# --- a run ---------------------------------------------------------------------------------

def test_an_infographic_is_drawn_stored_and_served(client, monkeypatch, workflow):
    add_ready_source(client, monkeypatch)
    response = start(client, aspect_ratio="1:1", instructions="  focus on the numbers  ")
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "running" and body["image_url"] is None and body["aspect_ratio"] == "1:1"

    done = finished(client, body["id"])
    assert done["status"] == "done" and done["stage"] == "" and done["error"] == ""
    assert done["title"] == "How Focus Beats Busyness"  # the prompt writer's name, not "Deep Work"
    assert done["image_url"] == f"/api/infographics/{body['id']}/image"
    assert done["review"] == {"reviewed": True, "attempts": 1, "scores": SCORES, "average": 4.5, "passed": True}

    sent = workflow.calls[0]
    assert sent["state"] == {"user_instruction": "focus on the numbers", "source_title": ["deep_work"], "image_aspect_ratio": "1:1"}
    assert sent["config"]["configurable"]["thread_id"] == body["id"]
    assert sent["stream_mode"] == "updates"

    image = client.get(done["image_url"])
    assert image.status_code == 200 and image.headers["content-type"] == "image/png" and image.content == PNG
    assert data_store.read_bytes(f"infographics/{body['id']}.png") == PNG  # kept in the data store
    assert not any(project_path(p).exists() for p in workflow.drawn)  # the tmp attempts are cleaned up
    assert [i["id"] for i in client.get(nb_url(client, "infographics")).json()] == [body["id"]]


def test_without_a_title_from_the_prompt_writer_the_sources_names_stay(client, monkeypatch, workflow):
    workflow.title = None
    add_ready_source(client, monkeypatch)
    assert finished(client, start(client).json()["id"])["title"] == "Deep Work"


def test_an_overlong_title_is_cut_to_what_the_api_allows(client, monkeypatch, workflow):
    workflow.title = "x" * 300
    add_ready_source(client, monkeypatch)
    assert len(finished(client, start(client).json()["id"])["title"]) == 120


@pytest.mark.parametrize("reply, title, prompt", [
    ("Infographic title: How Logos Reach the Brain\n\n**Overview**: a poster", "How Logos Reach the Brain", "**Overview**: a poster"),
    ("**Infographic title:**  \"Focus Wins\"\n**Overview**: x", "Focus Wins", "**Overview**: x"),
    ("  infographic title - Deep Work  \n\nbody\nmore", "Deep Work", "body\nmore"),
    ("Overview: no title line\nLayout: y", None, "Overview: no title line\nLayout: y"),
    ("Overview: the text says\nInfographic title: not first", None, "Overview: the text says\nInfographic title: not first"),
    ("Infographic title:\n\nbody", None, "body"),
])
def test_the_title_is_split_from_the_image_prompt(reply, title, prompt):
    assert infographic_gen.split_title(reply) == (title, prompt)


def test_the_prompt_writer_is_told_to_name_the_infographic():
    assert "Infographic title:" in infographic_gen.ENHANCER_SYSTEM_PROMPT


def test_the_brief_and_the_prompt_are_kept_with_the_image(client, monkeypatch, workflow):
    add_ready_source(client, monkeypatch)
    done = finished(client, start(client).json()["id"])
    assert done["brief"] == BRIEF and done["drawing_prompt"] == "a prompt"


def test_an_infographic_without_a_brief_still_lists(client):
    insert_infographic(client)
    [row] = client.get(nb_url(client, "infographics")).json()
    assert row["brief"] is None and row["drawing_prompt"] == ""


def test_the_default_shape_is_portrait(client, monkeypatch, workflow):
    add_ready_source(client, monkeypatch)
    body = start(client).json()
    finished(client, body["id"])
    assert body["aspect_ratio"] == "9:16"


def test_several_passes_report_how_many_it_took(client, monkeypatch, workflow):
    workflow.passes = 3
    add_ready_source(client, monkeypatch)
    done = finished(client, start(client).json()["id"])
    assert done["review"]["attempts"] == 3
    assert len(workflow.drawn) == 3 and not any(project_path(p).exists() for p in workflow.drawn)


def test_an_image_below_the_bar_is_reported_as_not_passed(client, monkeypatch, workflow):
    workflow.scores = {**SCORES, infographic_gen.RUBRIC_DIMENSIONS[0]: 2.0}
    add_ready_source(client, monkeypatch)
    done = finished(client, start(client).json()["id"])
    assert done["status"] == "done" and done["review"]["passed"] is False


def test_an_unreviewed_image_has_no_scores(client, monkeypatch, workflow):
    workflow.scores = {}
    add_ready_source(client, monkeypatch)
    done = finished(client, start(client).json()["id"])
    assert done["review"] == {"reviewed": False, "attempts": 1, "scores": {}, "average": None, "passed": None}


def test_a_failing_workflow_marks_the_infographic_failed(client, monkeypatch, workflow):
    workflow.fail_with = RuntimeError("generator is down")
    add_ready_source(client, monkeypatch)
    done = finished(client, start(client).json()["id"])
    assert done["status"] == "failed" and done["error"] == "generator is down" and done["image_url"] is None
    assert client.get(f"/api/infographics/{done['id']}/image").status_code == 404


def test_a_run_that_draws_nothing_fails(client, monkeypatch, workflow):
    monkeypatch.setattr(workflow, "stream", lambda *a, **k: iter([{"prompt_contextualization": {"prompt_w_context": "p"}}]))
    add_ready_source(client, monkeypatch)
    done = finished(client, start(client).json()["id"])
    assert done["status"] == "failed" and "no image" in done["error"]


class CostlyWorkflow(FakeWorkflow):
    """A workflow whose run makes a priced model call first (as the nodes do), then behaves like the fake."""

    def __init__(self, price, **kwargs):
        super().__init__(**kwargs)
        self.llm = GenericFakeChatModel(messages=iter([AIMessage(content="ok", response_metadata={"cost": price})]))

    def stream(self, state, config=None, stream_mode=None):
        RunnableLambda(lambda _: self.llm.invoke("draw")).invoke("go")  # a node gets the run's callbacks like this
        yield from super().stream(state, config, stream_mode)


@pytest.mark.parametrize("failure", [None, RuntimeError("boom")])
def test_an_infographic_keeps_what_it_cost_whether_it_succeeds_or_fails(client, monkeypatch, failure):
    fake = CostlyWorkflow(0.125, fail_with=failure)
    monkeypatch.setattr(infographic_gen, "get_image_gen_workflow", lambda: fake)
    add_ready_source(client, monkeypatch)
    infographic_id = start(client).json()["id"]
    finished(client, infographic_id)
    wait_for(lambda: db.one("SELECT llm_cost FROM infographics WHERE id = ?", [infographic_id])["llm_cost"])
    assert db.one("SELECT llm_cost FROM infographics WHERE id = ?", [infographic_id])["llm_cost"] == pytest.approx(0.125)


# --- the API ---------------------------------------------------------------------------------

def test_an_unknown_infographic_is_404(client):
    assert client.get("/api/infographics/nope").status_code == 404
    assert client.get("/api/infographics/nope/image").status_code == 404
    assert client.delete("/api/infographics/nope").status_code == 404


def test_the_list_is_newest_first(client):
    insert_infographic(client, "old")
    db.update("infographics", "id", "old", created_at=1.0)
    insert_infographic(client, "new")
    db.update("infographics", "id", "new", created_at=2.0)
    assert [i["id"] for i in client.get(nb_url(client, "infographics")).json()] == ["new", "old"]


def test_a_running_infographic_cannot_be_deleted(client):
    insert_infographic(client, status="running")
    assert client.delete("/api/infographics/i1").status_code == 409


def test_deleting_removes_the_row_and_the_image(client):
    data_store.write_bytes("infographics/i1.png", PNG)
    insert_infographic(client, img_path=str(data_store.local_path("infographics/i1.png")))
    assert client.delete("/api/infographics/i1").status_code == 204
    assert db.one("SELECT 1 FROM infographics WHERE id = 'i1'") is None
    assert not data_store.exists("infographics/i1.png")


def test_a_failed_infographic_without_an_image_can_be_deleted(client):
    insert_infographic(client, status="failed")
    assert client.delete("/api/infographics/i1").status_code == 204


def test_a_restart_fails_the_running_ones(client):
    insert_infographic(client, "a", status="running")
    insert_infographic(client, "b", status="done")
    infographic_creation.recover_interrupted()
    assert infographic_creation.get_infographic("a")["status"] == "failed"
    assert "restart" in infographic_creation.get_infographic("a")["error"]
    assert infographic_creation.get_infographic("b")["status"] == "done"


# --- notebooks and costs ------------------------------------------------------------------------

def test_the_notebook_counts_its_infographics(client):
    insert_infographic(client)
    assert notebooks.get_notebook(client.nb)["infographic_count"] == 1


def test_a_notebook_with_a_running_infographic_cannot_be_deleted(client):
    insert_infographic(client, status="running")
    assert client.delete(f"/api/notebooks/{client.nb}").status_code == 409


def test_deleting_a_notebook_removes_its_infographics_and_their_images(client):
    data_store.write_bytes("infographics/i1.png", PNG)
    insert_infographic(client, img_path=str(data_store.local_path("infographics/i1.png")))
    assert client.delete(f"/api/notebooks/{client.nb}").status_code == 204
    assert db.one("SELECT 1 FROM infographics") is None
    assert not data_store.exists("infographics/i1.png")


def test_the_cost_list_includes_infographics(client):
    insert_infographic(client)
    db.update("infographics", "id", "i1", llm_cost=0.5)
    costs = llm_usage.notebook_costs(client.nb)
    assert [i["id"] for i in costs["infographics"]] == ["i1"] and costs["total"] == pytest.approx(0.5)
