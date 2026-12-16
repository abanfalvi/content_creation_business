"""Reports: the formats, the request checks, the background run with a scripted writer, the API and the digest tool."""
import asyncio
from types import SimpleNamespace

import pytest
from conftest import make_pdf, nb_url, wait_for
from langchain_core.messages import AIMessage, HumanMessage

from podcast_generation import data_store
from podcast_generation.agents.report_specialists.report_writer import agent as writer_agent
from podcast_generation.agents.report_specialists.report_writer.tools import ReportAgentContext, ReportWriterTools
from podcast_generation.book_preprocessing import source_meta
from podcast_generation.services import db, reports, sources

REPORT = (
    "# **Deep Work: The Big Ideas**\n\n"
    "## Summary\nFocus is rare and valuable.\n\n"
    "| Rule | Idea |\n|---|---|\n| 1 | Work deeply |\n\n"
    "> [!NOTE]\n> Embrace boredom.\n\n"
    "```mermaid\nflowchart TD\n    A[\"Focus\"] --> B[\"Value\"]\n```\n"
)


class FakeWriter:
    """Stands in for the report writer agent: returns a scripted reply (or raises it) and records what it was given."""

    def __init__(self, reply=REPORT):
        self.reply = reply
        self.calls = []

    async def ainvoke(self, first_input, config=None, context=None):
        self.calls.append({"input": first_input, "config": config, "context": context})
        if isinstance(self.reply, Exception):
            raise self.reply
        return {"messages": [HumanMessage("Write the report."), AIMessage(content=self.reply)]}


@pytest.fixture()
def writer(monkeypatch):
    fake = FakeWriter()
    monkeypatch.setattr(writer_agent, "build_report_writer_model", lambda *a, **k: None)
    monkeypatch.setattr(writer_agent, "build_report_writer_agent", lambda model: fake)
    return fake


@pytest.fixture(autouse=True)
def digests(monkeypatch):
    """No LLM calls: record which sources a report asked a digest for."""
    built = []
    monkeypatch.setattr(reports, "digest_book_sync", lambda title, force=False: built.append(title) or "ok")
    return built


def add_ready_source(client, monkeypatch, name="Deep_Work.pdf"):
    async def fake(*a, **k):
        return "ok"

    monkeypatch.setattr(sources, "preprocess_book", fake)
    client.post(nb_url(client, "sources"), files=[("files", (name, make_pdf(), "application/pdf"))])
    wait_for(lambda: all(s["status"] == "ready" for s in client.get(nb_url(client, "sources")).json()))


def start(client, **body):
    body.setdefault("source_slugs", ["deep_work"])
    return client.post(nb_url(client, "reports"), json=body)


def finished(client, report_id):
    return wait_for(lambda: (r := client.get(f"/api/reports/{report_id}").json())["status"] != "running" and r)


def insert_report(client, report_id="r1", status="done", created_at=1.0, slugs=("deep_work",), content="# T"):
    db.insert("reports", {
        "id": report_id, "notebook_id": client.nb, "title": "T", "format": "briefing_doc", "source_slugs": list(slugs),
        "status": status, "content": content, "error": "", "created_at": created_at,
    })


# --- the shipped formats ----------------------------------------------------------------------

def test_the_shipped_report_formats_are_listed_in_order_with_one_default():
    listed = reports.list_report_formats()

    assert [f["id"] for f in listed] == ["custom", "briefing_doc", "study_guide", "blog_post"]
    assert [f["id"] for f in listed if f["default"]] == ["briefing_doc"]
    assert [f["id"] for f in listed if f["needs_description"]] == ["custom"]
    assert all(set(f) == {"id", "label", "description", "default", "needs_description"} for f in listed)  # nothing meant for the agent
    assert all(f["label"] and f["description"] for f in listed)


def test_every_report_format_has_instructions_and_none_asks_for_citations():
    for fmt_id in ("custom", "briefing_doc", "study_guide", "blog_post"):
        fmt = reports.get_report_format(fmt_id)
        assert fmt.body.strip()
        assert "citation" not in fmt.body.lower(), fmt_id  # reports carry none


def test_report_formats_are_separate_from_episode_formats():
    assert reports.get_report_format(None).id == "briefing_doc"
    with pytest.raises(reports.ReportError) as err:
        reports.get_report_format("deep_dive")  # an episode format
    assert err.value.status_code == 422 and "briefing_doc" in str(err.value)


# --- checking a request -----------------------------------------------------------------------

def test_resolve_request_trims_and_drops_the_description_for_formats_that_do_not_need_it():
    fmt, instructions, description = reports.resolve_request("briefing_doc", "  focus on rules  ", "  ignored  ")

    assert (fmt.id, instructions, description) == ("briefing_doc", "focus on rules", "")


def test_resolve_request_uses_the_default_format_when_none_is_named():
    assert reports.resolve_request(None, None, None)[0].id == "briefing_doc"
    assert reports.resolve_request("", "", "")[0].id == "briefing_doc"


def test_the_create_your_own_format_requires_a_description():
    with pytest.raises(reports.ReportError) as err:
        reports.resolve_request("custom", "", "   ")
    assert err.value.status_code == 422 and "description" in str(err.value) and "episode" not in str(err.value)

    assert reports.resolve_request("custom", "", " a one page memo ")[2] == "a one page memo"


def test_overlong_instructions_and_descriptions_are_refused():
    too_long = "x" * (reports.MAX_INSTRUCTIONS + 1)
    with pytest.raises(reports.ReportError) as err:
        reports.resolve_request("briefing_doc", too_long, None)
    assert err.value.status_code == 422
    with pytest.raises(reports.ReportError):
        reports.resolve_request("custom", "", too_long)


def test_the_brief_is_the_report_version_with_the_format_the_description_and_the_instructions():
    fmt = reports.get_report_format("custom")

    brief = reports.compose_brief(fmt, "Keep it short", "A memo for the board")

    assert brief and brief.startswith("<!-- format: custom -->") and "# Report brief" in brief
    assert "Report format: Create your own" in brief
    assert "A memo for the board" in brief and "Keep it short" in brief
    assert "Episode" not in brief and "episode" not in brief


# --- tidying the model's output ----------------------------------------------------------------

def test_clean_report_unwraps_an_outer_markdown_fence_but_keeps_a_mermaid_one():
    wrapped = "```markdown\n# Title\n\ntext\n\n```mermaid\nflowchart TD\n    A[\"x\"] --> B[\"y\"]\n```\n```"

    cleaned = reports._clean_report(wrapped)

    assert cleaned.startswith("# Title") and cleaned.count("```") == 2
    assert "```mermaid" in cleaned and not cleaned.endswith("```markdown")


def test_clean_report_drops_a_preamble_before_the_title():
    assert reports._clean_report("Here is your report:\n\n# Title\n\nbody") == "# Title\n\nbody"
    assert reports._clean_report("no heading at all") == "no heading at all"
    assert reports._clean_report("   ") == ""


@pytest.mark.parametrize("markdown, expected", [
    ("# **Deep Work: The Big Ideas**\n\nbody", "Deep Work: The Big Ideas"),
    ("intro\n# `Code` title.\n", "Code title"),
    ("## only a section\n", "fallback"),
    ("no heading", "fallback"),
    ("# snake_case_name stays\n", "snake_case_name stays"),
    ("# " + "w" * 300, "w" * reports._TITLE_MAX_CHARS),
])
def test_extract_title(markdown, expected):
    assert reports._extract_title(markdown, "fallback") == expected


def test_the_report_is_the_last_answer_not_a_tool_request():
    calling = AIMessage(content="", tool_calls=[{"name": "semantic_search_sources", "args": {"query": "x"}, "id": "1"}])

    assert reports._final_text([HumanMessage("go"), AIMessage(content="# Done"), calling]) == "# Done"
    assert reports._final_text([HumanMessage("go"), calling]) == ""
    assert reports._final_text([]) == ""


# --- making a report ---------------------------------------------------------------------------

def test_a_report_is_written_in_the_background_and_stored(client, monkeypatch, writer, digests):
    add_ready_source(client, monkeypatch)

    started = start(client, instructions="Focus on the rules")
    assert started.status_code == 202
    body = started.json()
    assert body["status"] == "running" and body["format"] == "briefing_doc" and body["title"] == "Deep Work"
    assert body["source_slugs"] == ["deep_work"] and "content" not in body

    done = finished(client, body["id"])
    assert done["status"] == "done" and done["error"] == ""
    assert done["title"] == "Deep Work: The Big Ideas"  # taken from the report's own heading
    assert "| Rule | Idea |" in done["content"] and "```mermaid" in done["content"] and "> [!NOTE]" in done["content"]
    assert digests == ["Deep Work"]


def test_the_writer_is_given_the_sources_the_brief_and_the_slugs_to_read(client, monkeypatch, writer):
    add_ready_source(client, monkeypatch)

    finished(client, start(client, format="study_guide", instructions="Focus on rules").json()["id"])

    (call,) = writer.calls
    assert call["input"] == {"messages": [("user", "Write the report.")]}  # the rules live in the system prompt
    configurable = call["config"]["configurable"]
    assert configurable["source_slugs"] == ["deep_work"] and configurable["unindexed_slugs"] == []
    assert '"Deep Work"' in configurable["source_selection"]
    assert "# Report brief" in configurable["user_description"] and "Study guide" in configurable["user_description"]
    assert "Focus on rules" in configurable["user_description"]
    assert call["context"] == ReportAgentContext(book_titles=["deep_work"])


def test_a_short_transcript_is_read_whole_and_gets_no_digest(client, monkeypatch, writer, digests):
    add_ready_source(client, monkeypatch)
    db.update("sources", "slug", "deep_work", indexed=0)

    finished(client, start(client).json()["id"])

    assert digests == []  # nothing to digest
    assert writer.calls[0]["config"]["configurable"]["unindexed_slugs"] == ["deep_work"]


def test_a_report_can_combine_several_sources(client, monkeypatch, writer, digests):
    add_ready_source(client, monkeypatch, "Deep_Work.pdf")
    add_ready_source(client, monkeypatch, "Atomic_Habits.pdf")

    body = start(client, source_slugs=["deep_work", "atomic_habits", "deep_work"]).json()  # a repeat counts once

    assert body["source_slugs"] == ["deep_work", "atomic_habits"] and body["title"] == "Deep Work, Atomic Habits"
    finished(client, body["id"])
    assert sorted(digests) == ["Atomic Habits", "Deep Work"]
    assert writer.calls[0]["context"].book_titles == ["deep_work", "atomic_habits"]


def test_the_model_wrapping_the_report_in_a_fence_is_undone(client, monkeypatch, writer):
    add_ready_source(client, monkeypatch)
    writer.reply = "Sure!\n\n```markdown\n# Wrapped\n\nbody\n```"

    done = finished(client, start(client).json()["id"])

    assert done["status"] == "done" and done["title"] == "Wrapped" and done["content"].startswith("# Wrapped")


def test_a_failing_writer_marks_the_report_failed_with_the_reason(client, monkeypatch, writer):
    add_ready_source(client, monkeypatch)
    writer.reply = RuntimeError("model is down")

    failed = finished(client, start(client).json()["id"])

    assert failed["status"] == "failed" and failed["error"] == "model is down" and failed["title"] == "Deep Work"


def test_an_empty_reply_is_a_failure_and_not_an_empty_report(client, monkeypatch, writer):
    add_ready_source(client, monkeypatch)
    writer.reply = "   "

    failed = finished(client, start(client).json()["id"])

    assert failed["status"] == "failed" and failed["error"] == "The model returned no report." and failed["content"] == ""


def test_a_digest_failure_marks_the_report_failed_instead_of_leaving_it_running(client, monkeypatch, writer):
    add_ready_source(client, monkeypatch)

    def broken(title, force=False):
        raise OSError("digest model unreachable")

    monkeypatch.setattr(reports, "digest_book_sync", broken)

    failed = finished(client, start(client).json()["id"])

    assert failed["status"] == "failed" and "digest model unreachable" in failed["error"] and writer.calls == []


def test_a_source_removed_while_the_report_waits_fails_the_report(client, monkeypatch, writer):
    insert_report(client, status="running", slugs=("gone_source",))
    fmt = reports.get_report_format(None)

    asyncio.run(reports.run_report("r1", fmt))

    row = reports.require_report("r1")
    assert row["status"] == "failed" and "removed" in row["error"] and writer.calls == []


def test_running_a_report_that_was_deleted_does_nothing(client, writer):
    asyncio.run(reports.run_report("nope", reports.get_report_format(None)))  # must not raise

    assert writer.calls == []


# --- refusing a request -------------------------------------------------------------------------

def test_the_request_is_checked_before_a_row_is_made(client, monkeypatch, writer):
    add_ready_source(client, monkeypatch)

    assert start(client, source_slugs=[]).status_code == 422
    assert start(client, source_slugs=["nope"]).status_code == 404
    assert start(client, format="deep_dive").status_code == 422  # an episode format
    assert start(client, format="custom").status_code == 422  # needs a description
    assert start(client, instructions="x" * 2000).status_code == 422
    assert client.post("/api/notebooks/missing/reports", json={"source_slugs": ["deep_work"]}).status_code == 404
    assert client.get(nb_url(client, "reports")).json() == []


def test_a_source_that_is_still_processing_is_refused(client, monkeypatch, writer):
    add_ready_source(client, monkeypatch)
    db.update("sources", "slug", "deep_work", status="processing")

    refused = start(client)

    assert refused.status_code == 409 and "has not finished processing" in refused.json()["detail"]


def test_sources_of_another_notebook_are_refused(client, monkeypatch, writer):
    add_ready_source(client, monkeypatch)
    other = client.post("/api/notebooks", json={"title": "Other"}).json()["id"]

    refused = client.post(f"/api/notebooks/{other}/reports", json={"source_slugs": ["deep_work"]})

    assert refused.status_code == 422 and "this notebook" in refused.json()["detail"]


def test_a_source_in_use_by_a_running_report_or_episode_is_refused(client, monkeypatch, writer):
    add_ready_source(client, monkeypatch)
    insert_report(client, "busy", status="running")

    assert start(client).status_code == 409
    db.update("reports", "id", "busy", status="done")

    db.insert("jobs", {"id": "j1", "notebook_id": client.nb, "kind": "generate", "slug": "deep_work", "status": "running",
                       "stage": "content", "error": "", "created_at": 1.0, "updated_at": 1.0})
    assert start(client).status_code == 409


def test_an_episode_waiting_for_approval_does_not_block_a_report(client, monkeypatch, writer):
    add_ready_source(client, monkeypatch)
    db.insert("jobs", {"id": "j1", "notebook_id": client.nb, "kind": "generate", "slug": "deep_work",
                       "status": "awaiting_approval", "stage": "content", "error": "", "created_at": 1.0, "updated_at": 1.0})

    assert start(client).status_code == 202


# --- the list, reading and deleting --------------------------------------------------------------

def test_the_list_is_newest_first_and_has_no_content(client):
    insert_report(client, "old", created_at=1.0, content="# Old")
    insert_report(client, "new", created_at=2.0, content="# New")

    listed = client.get(nb_url(client, "reports")).json()

    assert [r["id"] for r in listed] == ["new", "old"]
    assert all("content" not in r for r in listed)
    assert set(listed[0]) == {"id", "title", "format", "status", "error", "source_slugs", "created_at"}


def test_one_report_is_read_with_its_content_and_an_unknown_one_is_a_404(client):
    insert_report(client, "r1", content="# Hello\n\nbody")

    got = client.get("/api/reports/r1").json()

    assert got["content"] == "# Hello\n\nbody" and got["status"] == "done"
    assert client.get("/api/reports/nope").status_code == 404


def test_the_formats_endpoint_lists_the_report_formats(client):
    listed = client.get("/api/reports-formats").json()

    assert [f["id"] for f in listed] == ["custom", "briefing_doc", "study_guide", "blog_post"]


def test_deleting_a_report(client):
    insert_report(client, "r1", status="running")
    assert client.delete("/api/reports/r1").status_code == 409  # still being made
    db.update("reports", "id", "r1", status="done")

    assert client.delete("/api/reports/r1").status_code == 204
    assert client.get("/api/reports/r1").status_code == 404
    assert client.delete("/api/reports/r1").status_code == 404


def test_a_restart_fails_the_reports_that_were_running(client):
    insert_report(client, "running", status="running")
    insert_report(client, "done", status="done")

    reports.recover_interrupted()

    assert reports.require_report("running")["status"] == "failed"
    assert "restart" in reports.require_report("running")["error"]
    assert reports.require_report("done")["status"] == "done"


def test_a_report_queued_before_a_restart_is_not_written_once_it_was_failed(client, monkeypatch):
    from podcast_generation import worker

    written = []

    async def fake_write(report, *args):
        written.append(report["id"])

    monkeypatch.setattr(reports, "_write_report", fake_write)
    insert_report(client, "failed", status="running")
    insert_report(client, "live", status="running")
    reports._set("failed", status="failed", error="Interrupted by a server restart. Start it again.")

    for report_id in ("failed", "live"):
        worker.write_report.call_local(report_id, "briefing_doc", "", "")

    assert written == ["live"]
    assert reports.require_report("failed")["status"] == "failed"


# --- the notebook ----------------------------------------------------------------------------------

def test_the_notebook_counts_its_reports(client):
    insert_report(client, "a")
    insert_report(client, "b")

    notebook = client.get(f"/api/notebooks/{client.nb}").json()

    assert notebook["report_count"] == 2


def test_deleting_a_notebook_removes_its_reports_and_waits_for_a_running_one(client):
    insert_report(client, "running", status="running")
    refused = client.delete(f"/api/notebooks/{client.nb}")
    assert refused.status_code == 409 and "report" in refused.json()["detail"]

    db.update("reports", "id", "running", status="done")
    assert client.delete(f"/api/notebooks/{client.nb}").status_code == 204
    assert db.query("SELECT id FROM reports") == []


# --- the digest tool ------------------------------------------------------------------------------

def read_digests(*slugs):
    runtime = SimpleNamespace(context=ReportAgentContext(book_titles=list(slugs)))
    return ReportWriterTools.read_book_digest.func(runtime=runtime)


def make_source_files(slug, title, *, indexed=True, digest=None, text=None):
    source_meta.write_meta(slug, title=title, indexed=indexed)
    if digest is not None:
        data_store.write_text(f"{slug}/book_digest.md", digest)
    if text is not None:
        data_store.write_text(source_meta.book_rel(slug), text)


def test_the_digest_tool_returns_each_sources_digest_under_its_title():
    make_source_files("rep_digest_a", "Book A", digest="THESIS A")
    make_source_files("rep_digest_b", "Book B", digest="THESIS B")

    out = read_digests("rep_digest_a", "rep_digest_b")

    assert "=== SOURCE: Book A ===\n\nTHESIS A" in out and "=== SOURCE: Book B ===\n\nTHESIS B" in out
    assert out.index("Book A") < out.index("Book B")


def test_a_short_transcript_sends_the_writer_to_read_full_source_and_has_no_digest_lookup():
    make_source_files("rep_digest_short", "A Talk", indexed=False, text="first line\nsecond line\n")

    out = read_digests("rep_digest_short")

    assert "=== SOURCE: A Talk ===" in out and "no digest" in out
    assert "read_full_source" in out  # the text itself is read with that tool, not returned here
    assert "first line" not in out and "second line" not in out
    assert "persona" not in out and "No digest could be read" not in out


def test_a_source_without_a_digest_does_not_hide_the_others():
    make_source_files("rep_digest_missing", "No Digest Book")
    make_source_files("rep_digest_ok", "Good Book", digest="GOOD DIGEST")
    make_source_files("rep_digest_talk", "Talk", indexed=False, text="spoken words\n")

    out = read_digests("rep_digest_missing", "rep_digest_ok", "rep_digest_talk")

    assert "No digest could be read" in out and "semantic_search_sources" in out
    assert "retrieve_info" not in out and "read_book_content" not in out  # the other agents' tools
    assert "GOOD DIGEST" in out
    assert "=== SOURCE: Talk ===" in out and "read_full_source" in out and "spoken words" not in out
