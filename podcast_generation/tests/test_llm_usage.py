"""What the model calls of each chat, report and episode cost: the callback, how it is stored and what the API lists."""
import asyncio
import json
import sqlite3
from types import SimpleNamespace
from typing import TypedDict

import pytest
from conftest import make_pdf, nb_url, wait_for
from langchain_core.documents import Document
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langchain_core.runnables import RunnableLambda
from langgraph.graph import END, START, StateGraph

from podcast_generation import reranker
from podcast_generation.agents.content_specialists.script_planner_agent import agent as planner_agent
from podcast_generation.agents.production_specialists import voice_tools
from podcast_generation.agents.qa_chat import guardrail
from podcast_generation.agents.report_specialists.report_writer import agent as writer_agent
from podcast_generation.book_preprocessing import embeddings, video
from podcast_generation.services import chat, db, generation, llm_usage, reports, sources

REAL_JUDGE = guardrail._grounded_probability  # conftest replaces it with a stub for every test


def priced(cost, text="ok"):
    return AIMessage(content=text, response_metadata={"cost": cost})


def model(*messages):
    return GenericFakeChatModel(messages=iter(messages))


def finished_call(message) -> LLMResult:
    return LLMResult(generations=[[ChatGeneration(message=message)]])


# --- the callback ------------------------------------------------------------------------------

def test_the_callback_adds_up_every_priced_call_of_a_run():
    cb = llm_usage.CostCallback()
    llm = model(priced(0.25), priced(0.5))

    RunnableLambda(lambda _: [llm.invoke("a"), llm.invoke("b")]).invoke("go", config={"callbacks": [cb]})

    assert cb.total == pytest.approx(0.75)
    assert cb.unpriced == []


def test_a_call_made_by_a_nested_agent_with_its_own_config_is_still_counted():
    """The director runs its sub-agents with `config={"configurable": {...}}` and no callbacks of their own."""
    cb = llm_usage.CostCallback()
    inner = model(priced(0.25))

    def sub_agent(_):
        return inner.invoke("hi", config={"configurable": {"thread_id": "job::script_drafter"}}).content

    RunnableLambda(sub_agent).invoke("go", config={"callbacks": [cb]})

    assert cb.total == pytest.approx(0.25)


def test_a_free_call_is_a_price_not_a_missing_one():
    cb = llm_usage.CostCallback()

    cb.on_llm_end(finished_call(AIMessage(content="x", response_metadata={"cost": 0, "id": "gen-free"})))

    assert cb.total == 0 and cb.unpriced == []


def test_a_streamed_call_has_no_price_but_keeps_its_generation_id():
    cb = llm_usage.CostCallback()

    cb.on_llm_end(finished_call(AIMessage(content="x", response_metadata={"id": "gen-abc"})))
    cb.on_llm_end(finished_call(AIMessage(content="y", response_metadata={"id": "chatcmpl-not-openrouter"})))
    cb.on_llm_end(finished_call(AIMessage(content="z")))

    assert cb.total == 0
    assert cb.unpriced == ["gen-abc"]  # only an OpenRouter generation id can be looked up


def test_settle_prices_the_calls_that_came_back_without_one(monkeypatch):
    prices = {"gen-1": 0.125, "gen-2": None}  # None: OpenRouter could not say
    monkeypatch.setattr(llm_usage, "_generation_cost", prices.get)
    cb = llm_usage.CostCallback()
    cb.unpriced = ["gen-1", "gen-2"]
    cb.total = 0.5

    llm_usage.settle(cb)

    assert cb.total == pytest.approx(0.625)
    assert cb.unpriced == []


class FakeClient:
    """Stands in for the OpenRouter SDK client: the generation's stats are not published for the first calls."""

    def __init__(self, fail_times):
        self.fail_times = fail_times
        self.calls = 0
        self.generations = self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_generation(self, id):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError("404: not found yet")
        return type("R", (), {"data": type("D", (), {"total_cost": 0.04})()})()


def test_the_generation_lookup_waits_for_the_stats_to_be_published(monkeypatch):
    client = FakeClient(fail_times=2)
    monkeypatch.setattr(llm_usage, "OpenRouter", lambda **kw: client)
    monkeypatch.setattr(llm_usage, "_LOOKUP_WAIT", 0)

    assert llm_usage._generation_cost("gen-1") == pytest.approx(0.04)
    assert client.calls == 3


def test_a_lookup_that_never_works_gives_no_price_instead_of_an_error(monkeypatch):
    client = FakeClient(fail_times=99)
    monkeypatch.setattr(llm_usage, "OpenRouter", lambda **kw: client)
    monkeypatch.setattr(llm_usage, "_LOOKUP_WAIT", 0)

    assert llm_usage._generation_cost("gen-1") is None
    assert client.calls == llm_usage._LOOKUP_ATTEMPTS


# --- storing -----------------------------------------------------------------------------------

def test_store_adds_to_the_row_once_however_often_it_is_called(client):
    chat = client.post(nb_url(client, "chat/sessions")).json()
    cb = llm_usage.CostCallback()
    cb.add(0.25)

    llm_usage.store("sessions", chat["id"], cb)
    llm_usage.store("sessions", chat["id"], cb)  # the chat calls it again from its `finally`
    cb.add(0.5)
    llm_usage.store("sessions", chat["id"], cb)  # the next turn of the same chat

    assert db.one("SELECT llm_cost FROM sessions WHERE id = ?", [chat["id"]])["llm_cost"] == pytest.approx(0.75)


def test_store_only_writes_to_tables_that_keep_a_cost(client):
    with pytest.raises(ValueError):
        llm_usage.store("notebooks", client.nb, llm_usage.CostCallback())


def test_a_database_from_before_costs_gains_the_columns(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, notebook_id TEXT, title TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL);"
        "INSERT INTO sessions VALUES ('s1', 'n1', 'Old chat', 1, 1);"
    )
    old.commit()
    old.close()

    db.init(path)

    assert db.one("SELECT llm_cost FROM sessions WHERE id = 's1'")["llm_cost"] == 0
    for table in db.COST_TABLES:
        assert "llm_cost" in {row["name"] for row in db._conn.execute(f"PRAGMA table_info({table})")}


# --- the runs record their cost ----------------------------------------------------------------

def add_ready_source(client, monkeypatch, name="Deep_Work.pdf"):
    async def fake(*a, **k):
        return "ok"

    monkeypatch.setattr(sources, "preprocess_book", fake)
    client.post(nb_url(client, "sources"), files=[("files", (name, make_pdf(), "application/pdf"))])
    wait_for(lambda: all(s["status"] == "ready" for s in client.get(nb_url(client, "sources")).json()))


class CostlyGraph:
    """An episode graph whose run makes a priced model call (as a nested agent would), then returns or raises.

    The body runs as a runnable, like a node of a real graph, so it gets the run's callbacks the way a node does."""

    def __init__(self, *prices, then):
        self.llm = model(*(priced(p) for p in prices))
        self.then = then

    def _run(self, _):
        self.llm.invoke("draft", config={"configurable": {"thread_id": "t::sub"}})  # no callbacks of its own
        if isinstance(self.then, Exception):
            raise self.then
        return self.then

    def invoke(self, value, config=None):
        return RunnableLambda(self._run).invoke(value, config=config)


class Interrupt:
    def __init__(self, value):
        self.value = value


def test_an_episode_run_keeps_what_it_cost_even_when_it_fails_and_adds_the_next_stage(client, monkeypatch):
    add_ready_source(client, monkeypatch)
    monkeypatch.setattr(generation, "digest_book_sync", lambda title, force=False: "ok")
    gate = {"__interrupt__": [Interrupt({"action_requests": [{"description": "Review.\n\n---\n**Jordan:** Hi."}]})]}
    monkeypatch.setattr(generation, "get_content_director", lambda: CostlyGraph(0.25, then=gate))
    job_id = client.post("/api/generate", json={"source_slug": "deep_work"}).json()["id"]
    wait_for(lambda: client.get(f"/api/jobs/{job_id}").json()["status"] == "awaiting_approval")
    assert db.one("SELECT llm_cost FROM jobs WHERE id = ?", [job_id])["llm_cost"] == pytest.approx(0.25)

    # the user asks for changes: the director runs again, costs more, then fails
    monkeypatch.setattr(generation, "get_content_director", lambda: CostlyGraph(0.5, then=RuntimeError("boom")))
    client.post(f"/api/jobs/{job_id}/decision", json={"approved": False, "feedback": "shorter"})
    wait_for(lambda: client.get(f"/api/jobs/{job_id}").json()["status"] == "failed")

    assert db.one("SELECT llm_cost FROM jobs WHERE id = ?", [job_id])["llm_cost"] == pytest.approx(0.75)


class CostlyWriter:
    def __init__(self, price, reply):
        self.llm = model(priced(price))
        self.reply = reply

    async def _run(self, _):
        await self.llm.ainvoke("write", config={"configurable": {"thread_id": "t::sub"}})  # no callbacks of its own
        if isinstance(self.reply, Exception):
            raise self.reply
        return {"messages": [AIMessage(content=self.reply)]}

    async def ainvoke(self, first_input, config=None, context=None):
        return await RunnableLambda(self._run).ainvoke(first_input, config=config)


@pytest.mark.parametrize("reply, status", [("# **Report**\n\nText.", "done"), (RuntimeError("boom"), "failed")])
def test_a_report_keeps_what_it_cost_whether_it_succeeds_or_fails(client, monkeypatch, reply, status):
    add_ready_source(client, monkeypatch)
    monkeypatch.setattr(reports, "digest_book_sync", lambda title, force=False: "ok")
    monkeypatch.setattr(writer_agent, "build_report_writer_model", lambda *a, **k: None)
    monkeypatch.setattr(writer_agent, "build_report_writer_agent", lambda m: CostlyWriter(0.125, reply))

    report_id = client.post(nb_url(client, "reports"), json={"source_slugs": ["deep_work"]}).json()["id"]
    wait_for(lambda: client.get(f"/api/reports/{report_id}").json()["status"] == status)

    assert db.one("SELECT llm_cost FROM reports WHERE id = ?", [report_id])["llm_cost"] == pytest.approx(0.125)


def test_a_chat_turn_keeps_what_it_cost_including_calls_that_streamed(client, monkeypatch):
    """The streamed reply carries no price (langchain_openrouter drops it); it is looked up by generation id instead."""
    from test_chat import ScriptedModel

    from podcast_generation.agents.qa_chat import tools as qa_tools
    from podcast_generation.services import chat

    add_ready_source(client, monkeypatch)
    streamed = AIMessage(content="Work without distraction.", response_metadata={"id": "gen-streamed"})
    monkeypatch.setattr(qa_tools, "_search_chunks", lambda slugs, query, seen, top_n=8: ([], []))
    monkeypatch.setattr(chat, "build_chat_model", lambda: ScriptedModel(script=[streamed]))
    monkeypatch.setattr(chat, "build_title_model", lambda: ScriptedModel(script=[AIMessage(content="Chat title")]))
    monkeypatch.setattr(llm_usage, "_generation_cost", {"gen-streamed": 0.0625}.get)
    session = client.post(nb_url(client, "chat/sessions")).json()

    response = client.post(f"/api/chat/sessions/{session['id']}/messages", json={"message": "hi", "source_slugs": ["deep_work"]})

    assert response.status_code == 200
    assert db.one("SELECT llm_cost FROM sessions WHERE id = ?", [session["id"]])["llm_cost"] == pytest.approx(0.0625)
    assert "llm_cost" not in response.text  # the cost is read from the notebook's cost list, not streamed with the answer


# --- the hook: every model call inside `charging`, whatever thread or event loop it runs on -----------

def test_every_model_call_made_while_charging_is_counted_without_passing_anything_down():
    cb = llm_usage.CostCallback()
    llm = model(priced(0.25), priced(0.5))

    with llm_usage.charging(cb):
        llm.invoke("a")  # no config, no callbacks: like the digest or a title call
    llm.invoke("b")  # outside the block: not this run's

    assert cb.total == pytest.approx(0.25)


def test_calls_in_helper_threads_and_event_loops_of_the_run_are_counted():
    cb = llm_usage.CostCallback()
    llm = model(priced(0.125), priced(0.25), priced(0.5))

    async def digest():  # like digest_book_sync: a new event loop inside the run's thread
        await asyncio.to_thread(llm.invoke, "a")
        await llm.ainvoke("b")
        await llm.ainvoke("c")

    with llm_usage.charging(cb):
        asyncio.run(digest())

    assert cb.total == pytest.approx(0.875)


def test_parallel_graph_nodes_on_worker_threads_are_counted_model_and_raw_calls_alike():
    class State(TypedDict, total=False):
        done: list

    llm = model(priced(0.25), priced(0.25))
    raw_response = SimpleNamespace(usage=SimpleNamespace(cost=0.5))  # e.g. a rerank inside a tool

    def node(state):
        llm.invoke("think")
        llm_usage.charge_usage(raw_response)
        return {}

    graph = StateGraph(State)
    graph.add_node("b", node)
    graph.add_node("c", node)
    graph.add_edge(START, "b")
    graph.add_edge(START, "c")
    graph.add_edge("b", END)
    graph.add_edge("c", END)
    app = graph.compile()
    cb = llm_usage.CostCallback()

    with llm_usage.charging(cb):
        app.invoke({})

    assert cb.total == pytest.approx(1.5)


def test_two_runs_at_once_keep_their_costs_apart():
    async def run(price):
        cb = llm_usage.CostCallback()
        llm = model(priced(price))
        with llm_usage.charging(cb):
            await asyncio.sleep(0.01)
            await llm.ainvoke("x")
            await asyncio.sleep(0.01)
        return cb.total

    async def both():
        return await asyncio.gather(run(0.25), run(0.5))

    assert asyncio.run(both()) == [0.25, 0.5]


def test_charging_nothing_is_a_no_op_and_odd_responses_are_ignored():
    llm_usage.charge_usage(SimpleNamespace(usage=SimpleNamespace(cost=0.5)))  # no run in progress
    llm_usage.charge_generation("gen-1")

    cb = llm_usage.CostCallback()
    with llm_usage.charging(cb):
        llm_usage.charge_usage(SimpleNamespace())  # no usage at all
        llm_usage.charge_usage(SimpleNamespace(usage=SimpleNamespace(cost=None)))  # a provider that does not price
        llm_usage.charge_generation(None)
        llm_usage.charge_usage(SimpleNamespace(usage=SimpleNamespace(cost=0)))  # free is a price

    assert cb.total == 0 and cb.unpriced == []


# --- the calls that bypass LangChain report their own price -------------------------------------------

class FakeSdk:
    """Stands in for the OpenRouter SDK client: `sdk.<area>.<call>(...)` returns what the test gives it."""

    def __init__(self, **areas):
        for name, area in areas.items():
            setattr(self, name, SimpleNamespace(**area) if isinstance(area, dict) else area)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def cost_of(fn):
    """What the model calls made by `fn()` add up to."""
    cb = llm_usage.CostCallback()
    with llm_usage.charging(cb):
        fn()
    return cb.total, cb.unpriced


def test_reranking_is_counted(monkeypatch):
    result = SimpleNamespace(results=[SimpleNamespace(index=0, relevance_score=0.9)], usage=SimpleNamespace(cost=0.002))
    monkeypatch.setattr(reranker, "OpenRouter", lambda **kw: FakeSdk(rerank={"rerank": lambda **a: result}))

    total, _ = cost_of(lambda: reranker.OpenRouterRerank(top_n=1).compress_documents([Document(page_content="x")], "q"))

    assert total == pytest.approx(0.002)


def test_embedding_a_query_is_counted(monkeypatch):
    result = SimpleNamespace(data=[SimpleNamespace(index=0, embedding=[0.1])], usage=SimpleNamespace(cost=0.0003))
    monkeypatch.setattr(embeddings, "OpenRouter", lambda **kw: FakeSdk(embeddings={"generate": lambda **a: result}))

    total, _ = cost_of(lambda: embeddings.OpenRouterEmbedding().embed_query("focus"))

    assert total == pytest.approx(0.0003)


def test_the_grounding_judge_is_counted_even_when_it_gives_no_verdict(monkeypatch):
    result = SimpleNamespace(answers={}, usage=SimpleNamespace(cost=0.004))
    monkeypatch.setattr(guardrail, "OpenRouter", lambda **kw: FakeSdk(alpha=SimpleNamespace(decisions=SimpleNamespace(create=lambda **a: result))))

    total, _ = cost_of(lambda: REAL_JUDGE({"question": "q", "answer": "a", "findings": "f"}))

    assert total == pytest.approx(0.004)


def test_the_script_plan_judge_is_counted_and_still_returns_its_response(monkeypatch):
    result = SimpleNamespace(answers={}, usage=SimpleNamespace(cost=0.006))
    monkeypatch.setattr(planner_agent, "OpenRouter", lambda **kw: FakeSdk(alpha=SimpleNamespace(decisions=SimpleNamespace(create=lambda **a: result))))
    returned = []

    total, _ = cost_of(lambda: returned.append(planner_agent._judge_artifact({"artifact": "x"}, {"type": "noul"})))

    assert total == pytest.approx(0.006) and returned == [result]


def test_transcribing_a_part_is_counted(monkeypatch, tmp_path):
    part = tmp_path / "part.mp3"
    part.write_bytes(b"audio")

    async def transcribe(**kwargs):
        return SimpleNamespace(text=" hello ", usage=SimpleNamespace(cost=0.01))

    client = FakeSdk(stt={"create_transcription_async": transcribe})
    cb = llm_usage.CostCallback()
    with llm_usage.charging(cb):
        text = asyncio.run(video._transcribe_part(client, 0, part, "stt-model", None))

    assert text == "hello" and cb.total == pytest.approx(0.01)


@pytest.mark.parametrize("tts_model, counted", [("fish-audio/s2.1-pro-free:free", False), ("vendor/paid-tts", True)])
def test_a_speech_line_is_counted_by_its_generation_id_unless_the_voice_is_free(monkeypatch, tts_model, counted):
    class Audio:
        content = b"mp3"
        headers = {"x-generation-id": "gen-line-1"}

        def read(self):
            return self.content

    monkeypatch.setattr(voice_tools, "TTS_MODEL", tts_model)
    monkeypatch.setattr(voice_tools, "OpenRouter", lambda **kw: FakeSdk(tts={"create_speech": lambda **a: Audio()}))

    _, unpriced = cost_of(lambda: voice_tools.VoiceAgentsTools.generate_audio("Hello.", "alloy", "tmp/llm_usage_test.mp3"))

    assert unpriced == (["gen-line-1"] if counted else [])


# --- everything a run does is added to that run ---------------------------------------------------------

def test_an_episodes_naming_and_digest_count_towards_it_along_with_its_graphs(client, monkeypatch):
    from test_chat import ScriptedModel

    add_ready_source(client, monkeypatch)
    digested = []

    def digest(title, force=False):  # like digest_book_sync: its own event loop, model calls with no config
        digested.append(title)
        return asyncio.run(model(priced(0.0625)).ainvoke("digest")) and "ok"

    monkeypatch.setattr(generation, "digest_book_sync", digest)
    monkeypatch.setattr(chat, "build_title_model", lambda: ScriptedModel(script=[priced(0.125, "Focus, Critically")]))
    monkeypatch.setattr(generation, "get_content_director", lambda: CostlyGraph(0.25, then=RuntimeError("boom")))

    job_id = client.post("/api/generate", json={"source_slug": "deep_work", "instructions": "Focus on the rules"}).json()["id"]
    wait_for(lambda: client.get(f"/api/jobs/{job_id}").json()["status"] == "failed")

    assert digested  # the digest really ran, so its cost is in the sum below
    assert db.one("SELECT llm_cost FROM jobs WHERE id = ?", [job_id])["llm_cost"] == pytest.approx(0.4375)


def test_a_reports_digest_counts_towards_it(client, monkeypatch):
    add_ready_source(client, monkeypatch)
    monkeypatch.setattr(reports, "digest_book_sync", lambda title, force=False: asyncio.run(model(priced(0.0625)).ainvoke("d")) and "ok")
    monkeypatch.setattr(writer_agent, "build_report_writer_model", lambda *a, **k: None)
    monkeypatch.setattr(writer_agent, "build_report_writer_agent", lambda m: CostlyWriter(0.125, "# **Report**\n\nText."))

    report_id = client.post(nb_url(client, "reports"), json={"source_slugs": ["deep_work"]}).json()["id"]
    wait_for(lambda: client.get(f"/api/reports/{report_id}").json()["status"] == "done")

    assert db.one("SELECT llm_cost FROM reports WHERE id = ?", [report_id])["llm_cost"] == pytest.approx(0.1875)


def test_a_chat_counts_the_agent_the_judge_and_the_chats_name(client, monkeypatch):
    """The agent's reply streamed (priced by lookup), the grounding judge is a raw SDK call, the title a plain model call."""
    from test_chat import ScriptedModel

    from podcast_generation.agents.qa_chat import tools as qa_tools

    add_ready_source(client, monkeypatch)
    monkeypatch.setattr(qa_tools, "_search_chunks", lambda slugs, query, seen, top_n=8: ([], []))
    monkeypatch.setattr(chat, "build_chat_model", lambda: ScriptedModel(script=[
        AIMessage(content="Work without distraction.", response_metadata={"id": "gen-streamed"})]))
    monkeypatch.setattr(chat, "build_title_model", lambda: ScriptedModel(script=[priced(0.03125, "Chat title")]))
    monkeypatch.setattr(llm_usage, "_generation_cost", {"gen-streamed": 0.0625}.get)
    judged = SimpleNamespace(answers={}, usage=SimpleNamespace(cost=0.015625))
    monkeypatch.setattr(guardrail, "OpenRouter", lambda **kw: FakeSdk(alpha=SimpleNamespace(decisions=SimpleNamespace(create=lambda **a: judged))))
    monkeypatch.setattr(guardrail, "_grounded_probability", REAL_JUDGE)
    session = client.post(nb_url(client, "chat/sessions")).json()

    client.post(f"/api/chat/sessions/{session['id']}/messages", json={"message": "hi", "source_slugs": ["deep_work"]})

    assert db.one("SELECT llm_cost FROM sessions WHERE id = ?", [session["id"]])["llm_cost"] == pytest.approx(0.109375)


# --- what the API lists ------------------------------------------------------------------------

def test_the_notebook_lists_what_each_chat_report_and_episode_cost(client, monkeypatch):
    add_ready_source(client, monkeypatch)
    chat_id = client.post(nb_url(client, "chat/sessions")).json()["id"]
    db.update("sessions", "id", chat_id, llm_cost=0.25, title="About focus")
    db.insert("reports", {
        "id": "r1", "notebook_id": client.nb, "title": "Deep Work: Big Ideas", "format": "briefing_doc", "source_slugs": json.dumps(["deep_work"]),
        "status": "done", "content": "# T", "error": "", "created_at": 1.0, "llm_cost": 0.5,
    })
    named = generation._new_job("generate", "deep_work", client.nb, result={"episode_title": "Focus, Critically"})
    plain = generation._new_job("generate", "deep_work", client.nb, result={})
    db.update("jobs", "id", named["id"], llm_cost=1.0)
    db.update("jobs", "id", plain["id"], llm_cost=0.125, status="failed")

    body = client.get(nb_url(client, "llm-usage")).json()

    assert body["total"] == pytest.approx(1.875)
    assert [(c["title"], c["cost"]) for c in body["chats"]] == [("About focus", 0.25)]
    assert [(r["title"], r["format"], r["cost"]) for r in body["reports"]] == [("Deep Work: Big Ideas", "briefing_doc", 0.5)]
    podcasts = {p["id"]: p for p in body["podcasts"]}
    assert podcasts[named["id"]]["title"] == "Focus, Critically" and podcasts[named["id"]]["cost"] == 1.0
    assert podcasts[plain["id"]]["title"] == "Deep Work" and podcasts[plain["id"]]["status"] == "failed"  # the source's title


def test_another_notebooks_costs_are_not_listed(client):
    other = client.post("/api/notebooks", json={"title": "Other"}).json()["id"]
    chat_id = client.post(nb_url(client, "chat/sessions")).json()["id"]
    db.update("sessions", "id", chat_id, llm_cost=0.25)

    body = client.get(f"/api/notebooks/{other}/llm-usage").json()

    assert body == {"total": 0, "chats": [], "reports": [], "infographics": [], "podcasts": []}
    assert client.get("/api/notebooks/nope/llm-usage").status_code == 404
