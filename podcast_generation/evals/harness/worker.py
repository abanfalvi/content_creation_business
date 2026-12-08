"""Runs one job inside a workspace: `python -m evals.harness.worker <workspace>`.

Reads `<workspace>/job.json` and writes `<workspace>/result.json`. `PODCAST_HOME` must already point at the workspace,
which `workspace.run_worker` sees to. The package is imported inside the functions, after that has been checked.
"""
import asyncio
import base64
import hashlib
import importlib
import json
import logging
import re
import shutil
import struct
import sys
import time
import traceback
from collections import Counter
from pathlib import Path

# Reads the lettering of a finished image for the checks. It is part of the eval, not of the workflow under test:
# keep it fixed, or experiments stop being comparable.
IMAGE_READER_MODEL = "z-ai/glm-5.3-flash"
IMAGE_READER_PROMPT = (
    "Copy out all the text in this image exactly as it is drawn, one text block per line. Keep misspelled and garbled "
    "words as they are: do not correct, complete or explain anything. Output only the text."
)


class _Warnings(logging.Handler):
    """Collects warnings: the pipeline's fail-open paths (a skipped judge) are only visible there."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage()[:500])


def _assert_isolated(home: Path) -> None:
    """Refuse to run if anything would be written outside the workspace."""
    from podcast_generation import data_store, settings

    if settings.PROJECT_ROOT != home:
        raise SystemExit(f"Not isolated: the project root is {settings.PROJECT_ROOT}, not {home}.")
    if data_store.is_remote() or data_store.local_root().resolve() != home / "data":
        raise SystemExit(f"Not isolated: the data store is {data_store.store_uri()}.")


def _hashes(folder: Path) -> dict[str, str]:
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in folder.rglob("*") if p.is_file()}


def _agent_stats(state: dict) -> dict:
    """Which models answered and which tools were called, from the agent's final messages."""
    messages = state.get("messages") or []
    models = {m.response_metadata.get("model_name") for m in messages if m.type == "ai"}
    calls = Counter(call["name"] for m in messages if m.type == "ai" for call in m.tool_calls)
    return {
        "models_used": sorted(m for m in models if m),
        "tool_calls": dict(calls),
        "final_message": str(messages[-1].content) if messages else "",
    }


def _write_brief(job: dict, slug: str) -> None:
    from podcast_generation.services import formats

    fmt, instructions, description = formats.resolve(job.get("format"), job.get("instructions"), job.get("description"))
    formats.write_brief(slug, fmt, instructions, description)


def _assert_searchable(slug: str) -> None:
    """An indexed source with no chunks would not fail: its searches would just come back empty."""
    from podcast_generation.book_preprocessing.source_meta import is_indexed
    from podcast_generation.book_preprocessing.store import vector_store

    if is_indexed(slug) and not vector_store.get(where={"book_slug": slug}, limit=1)["ids"]:
        raise RuntimeError(f"'{slug}' is an indexed source, but the search index has none of its chunks.")


def _prepare_run(job: dict, output: str) -> tuple[str, str]:
    """The source's slug and where the output goes. Removes an older output, so the agent starts without one."""
    from podcast_generation import data_store
    from podcast_generation.agents.content_specialists.utils import get_book_path

    slug = get_book_path(job["book_title"])
    rel = f"{slug}/{output}"
    data_store.remove(rel)
    return slug, rel


def _modified(before: dict[str, str]) -> list[str]:
    from podcast_generation import data_store

    after = _hashes(data_store.local_root())
    return sorted(rel for rel, sha in before.items() if after.get(rel) != sha)


def _read(rel: str) -> str:
    from podcast_generation import data_store

    return data_store.read_text(rel) if data_store.is_file(rel) else ""


def _source_row(slug: str, title: str) -> dict:
    """What the report writer and the chat are told about a selected source."""
    from podcast_generation.book_preprocessing.source_meta import is_indexed, read_meta

    return {"slug": slug, "title": title, "kind": read_meta(slug).get("kind", "pdf"), "indexed": is_indexed(slug)}


# --- stages ---------------------------------------------------------------------------------

# The module each suite exercises, imported by `check`.
_AGENTS = "podcast_generation.agents."
SUITE_MODULES = {
    "planner": "content_specialists.script_planner_agent.agent",
    "expert": "content_specialists.expert_builder_agent.agent",
    "drafter": "content_specialists.script_drafter_agent.agent",
    "judges": "content_specialists.script_drafter_agent.revision_loop",
    "director": "content_specialists.director.agent",
    "report": "report_specialists.report_writer.agent",
    "qa": "qa_chat.agent",
    "infographic": "visual_specialists.infographic_workflow.infographic_gen",
}


def check(job: dict) -> dict:
    """No model calls: the workspace is isolated, the inputs are there and the agent imports."""
    from podcast_generation import data_store, settings
    from podcast_generation.agents.content_specialists.utils import get_book_path

    importlib.import_module(_AGENTS + SUITE_MODULES[job["suite"]])
    for needed in (job.get("needs"),):
        if needed and not (settings.PROJECT_ROOT / needed).is_file():
            raise FileNotFoundError(f"The fixture lacks: {needed}")
    slug = get_book_path(job["book_title"])
    needed = ["host_persona.md", f"{slug}/book_content.md", f"{slug}/expert_persona.md"]
    missing = [rel for rel in needed if not data_store.is_file(rel)]    
    if missing:
        raise FileNotFoundError(f"The fixture lacks: {', '.join(missing)}")
    _assert_searchable(slug)
    if job["suite"] == "report":  # reports have formats of their own
        from podcast_generation.services import reports

        reports.resolve_request(job.get("format"), job.get("instructions"), job.get("description"))
    elif job["suite"] == "infographic":
        from podcast_generation.agents.visual_specialists.infographic_workflow.state import (
            ASPECT_RATIOS,
        )

        if job["aspect_ratio"] not in ASPECT_RATIOS:
            raise ValueError(f"Unknown aspect ratio '{job['aspect_ratio']}', expected one of {ASPECT_RATIOS}")
    else:
        _write_brief(job, slug)
    return {"ok": True}


def planner(job: dict) -> dict:
    """The Script Planner, called the way `DirectorTools.call_script_drafter_agent` calls it."""
    from podcast_generation import data_store
    from podcast_generation.agents.content_specialists.director.tools import _with_brief
    from podcast_generation.agents.content_specialists.script_planner_agent.agent import (
        script_planner_agent,
    )
    from podcast_generation.agents.content_specialists.utils import get_book_path
    from podcast_generation.agents.models import SCRIPT_PLANNER_MODEL

    title = job["book_title"]
    slug = get_book_path(title)
    _write_brief(job, slug)
    before = _hashes(data_store.local_root())

    request = f"Plan the script for the next book: {title}"
    state = script_planner_agent.invoke(
        {"messages": [{"role": "user", "content": _with_brief(request, slug)}], "book_title": title},
        config={"configurable": {"thread_id": job["thread_id"]}, "metadata": {"eval_case": job["case"]}},
    )

    after = _hashes(data_store.local_root())
    plan_rel = f"{slug}/script_plan.md"
    return {
        "plan": data_store.read_text(plan_rel) if data_store.is_file(plan_rel) else "",
        "verify_attempts": state.get("verify_attempts", 0),
        "expected_model": SCRIPT_PLANNER_MODEL,
        "modified_inputs": sorted(rel for rel, sha in before.items() if after.get(rel) != sha),
        **_agent_stats(state),
    }


def prepare(job: dict) -> dict:
    """Build what a fixture still lacks: a new PDF's text and chunks, the digest, the expert persona."""
    from podcast_generation import data_store
    from podcast_generation.agents.content_specialists.director.tools import _with_brief
    from podcast_generation.agents.content_specialists.expert_builder_agent.agent import (
        expert_builder_agent,
    )
    from podcast_generation.agents.content_specialists.utils import get_book_path
    from podcast_generation.book_preprocessing.digest import digest_book_sync
    from podcast_generation.book_preprocessing.index_version import INDEX_VERSION
    from podcast_generation.book_preprocessing.pipeline import preprocess_book
    from podcast_generation.book_preprocessing.source_meta import is_indexed, read_meta

    title = job["book_title"]
    slug = get_book_path(title)
    built = []
    # The index version is recorded only once indexing has worked.
    if job.get("pdf") and read_meta(slug).get("index_version") != INDEX_VERSION:
        asyncio.run(preprocess_book(title, "", job["pdf"], 0, on_stage=print))
        built.append("PDF parsed and indexed")
    _assert_searchable(slug)
    if is_indexed(slug):  # a short transcript has no digest, as in `generation._ensure_digest`
        built.append(digest_book_sync(title))
    persona_rel = f"{slug}/expert_persona.md"
    if not data_store.is_file(persona_rel):
        query = _with_brief("Build the expert persona for this book", slug)
        try:
            expert_builder_agent.invoke(
                {"messages": [{"role": "user", "content": query}], "book_title": title},
                config={"configurable": {"thread_id": job["thread_id"]}},
            )
        except BaseException:
            data_store.remove(persona_rel)  # half a persona must not pass for a whole one on the next run
            raise
        built.append("expert persona")
    if not data_store.is_file(persona_rel) or not data_store.read_text(persona_rel).strip():
        data_store.remove(persona_rel)
        raise RuntimeError("The expert builder wrote no persona.")
    return {"built": built}


def expert(job: dict) -> dict:
    """The Expert Profile Builder, building a persona from nothing."""
    from podcast_generation import data_store
    from podcast_generation.agents.content_specialists.director.tools import _with_brief
    from podcast_generation.agents.content_specialists.expert_builder_agent.agent import (
        expert_builder_agent,
    )
    from podcast_generation.agents.models import EXPERT_BUILDER_MODEL

    slug, persona_rel = _prepare_run(job, "expert_persona.md")
    _write_brief(job, slug)
    before = _hashes(data_store.local_root())
    state = expert_builder_agent.invoke(
        {"messages": [{"role": "user", "content": _with_brief("Build the expert persona for this book", slug)}],
         "book_title": job["book_title"]},
        config={"configurable": {"thread_id": job["thread_id"]}, "metadata": {"eval_case": job["case"]}},
    )
    return {"persona": _read(persona_rel), "expected_model": EXPERT_BUILDER_MODEL,
            "modified_inputs": _modified(before), **_agent_stats(state)}


def drafter(job: dict) -> dict:
    """The Script Drafter, its revision loop included, working from a frozen plan."""
    from podcast_generation import data_store, settings
    from podcast_generation.agents.content_specialists.director.tools import _with_brief
    from podcast_generation.agents.content_specialists.script_drafter_agent.agent import (
        script_drafter_agent,
    )
    from podcast_generation.agents.models import SCRIPT_DRAFTER_MODEL

    slug, script_rel = _prepare_run(job, "script.md")
    plan = (settings.PROJECT_ROOT / job["needs"]).read_text(encoding="utf-8")
    data_store.write_text(f"{slug}/script_plan.md", plan)
    _write_brief(job, slug)
    before = _hashes(data_store.local_root())
    request = "Draft the script for the next podcast episode from the Script Planner's cited plan."
    state = script_drafter_agent.invoke(
        {"messages": [{"role": "user", "content": _with_brief(request, slug)}], "book_title": job["book_title"]},
        config={"configurable": {"thread_id": job["thread_id"]}, "metadata": {"eval_case": job["case"]}},
    )
    return {"script": _read(script_rel), "verify_attempts": state.get("verify_attempts", 0),
            "expected_model": SCRIPT_DRAFTER_MODEL, "modified_inputs": _modified(before), **_agent_stats(state)}


def judges(job: dict) -> dict:
    """The three script evaluators and the integrator, on a script written for the case."""
    from evals.harness import workspace
    from podcast_generation import data_store
    from podcast_generation.agents.content_specialists.script_drafter_agent.revision_loop import (
        revision_graph,
    )
    from podcast_generation.agents.models import track

    slug, script_rel = _prepare_run(job, "script.md")
    script = (workspace.PROBLEMS / "judges" / job["script_file"]).read_text(encoding="utf-8")
    data_store.write_text(script_rel, script)
    _write_brief(job, slug)
    before = _hashes(data_store.local_root())
    final = track(revision_graph).invoke({"book_title": job["book_title"]})
    return {
        "evaluators": {name: {"score": final.get(f"{name}_score"), "findings": final.get(f"{name}_findings", [])}
                       for name in ("fidelity", "structure", "depth")},
        "decision": final.get("integrator_decision", ""),
        "revision_instructions": final.get("revision_instructions", ""),
        "modified_inputs": _modified(before),
    }


def _altered(persona: str, job: dict) -> str:
    """The persona with the case's flaw: a section removed, a passage added after its title."""
    if heading := job.get("drop_section"):
        kept, count = re.subn(rf"(?ims)^## [^\n]*{re.escape(heading)}.*?(?=^## |\Z)", "", persona)
        if not count:
            raise ValueError(f"The persona has no '{heading}' section to remove.")
        persona = kept
    if added := job.get("insert"):
        first, _, rest = persona.partition("\n")
        persona = f"{first}\n\n{added.strip()}\n{rest}"
    return persona


def director(job: dict) -> dict:
    """The Content Director's review of a persona: one model call, so that no specialist agent runs.

    It gets the step's real prompt and tools, and we look at which tool it picks."""
    from langchain_core.messages import (
        AIMessage,
        HumanMessage,
        SystemMessage,
        ToolMessage,
    )

    from podcast_generation.agents.content_specialists.director.agent import (
        STEP_CONFIG,
        director_model,
    )
    from podcast_generation.agents.content_specialists.utils import get_book_path
    from podcast_generation.agents.models import DIRECTOR_MODEL

    slug = get_book_path(job["book_title"])
    persona = _altered(_read(f"{slug}/expert_persona.md"), job)
    step = STEP_CONFIG["review_expert_profile"]
    call = {"name": "build_expert_profile", "args": {"query": "Build the expert persona"}, "id": "call_expert"}
    reply = director_model.bind_tools(step["tools"]).invoke([
        SystemMessage(step["prompt"]),
        HumanMessage(f"Create the podcast episode for the source: {job['book_title']}"),
        AIMessage(content="", tool_calls=[call]),
        ToolMessage(content=f"The persona is ready.\n\n---\nCurrent persona:\n{persona}", tool_call_id="call_expert"),
    ])
    picked = reply.tool_calls[0] if reply.tool_calls else {}
    return {"decision": picked.get("name", ""), "feedback": picked.get("args", {}).get("query", str(reply.content))[:600],
            "expected_model": DIRECTOR_MODEL, "models_used": [reply.response_metadata.get("model_name") or DIRECTOR_MODEL]}


def report(job: dict) -> dict:
    """The Report Writer, called the way `services.reports._write_report` calls it, without the app's database."""
    from podcast_generation import data_store
    from podcast_generation.agents.content_specialists.utils import get_book_path
    from podcast_generation.agents.models import REPORT_WRITER_MODEL
    from podcast_generation.agents.report_specialists.report_writer.agent import (
        build_report_writer_agent,
        build_report_writer_model,
    )
    from podcast_generation.agents.report_specialists.report_writer.tools import (
        ReportAgentContext,
    )
    from podcast_generation.services import chat, reports

    slug = get_book_path(job["book_title"])
    row = _source_row(slug, job["book_title"])
    unindexed = [] if row["indexed"] else [slug]
    fmt, instructions, description = reports.resolve_request(
        job.get("format"), job.get("instructions"), job.get("description"))
    before = _hashes(data_store.local_root())
    state = build_report_writer_agent(build_report_writer_model()).invoke(
        {"messages": [("user", "Write the report.")]},
        config={"configurable": {
            "thread_id": job["thread_id"], "source_slugs": [slug], "unindexed_slugs": unindexed,
            "source_selection": chat.source_note([row], unindexed),
            "user_description": reports.compose_brief(fmt, instructions, description) or "",
        }, "metadata": {"eval_case": job["case"]}},
        context=ReportAgentContext(book_titles=[slug]),
    )
    return {"report": reports._clean_report(reports._final_text(state["messages"])),
            "expected_model": REPORT_WRITER_MODEL, "modified_inputs": _modified(before), **_agent_stats(state)}


def qa(job: dict) -> dict:
    """One question to the QA chat agent, grounding guardrail included."""
    from langchain_core.messages import HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver

    from podcast_generation import data_store
    from podcast_generation.agents.content_specialists.utils import get_book_path
    from podcast_generation.agents.models import CHAT_MODEL
    from podcast_generation.agents.qa_chat.agent import build_qa_chat_agent
    from podcast_generation.agents.qa_chat.guardrail import is_feedback
    from podcast_generation.services import chat

    slug = get_book_path(job["book_title"])
    row = _source_row(slug, job["book_title"])
    unindexed = [] if row["indexed"] else [slug]
    agent = build_qa_chat_agent(chat.build_chat_model(), InMemorySaver(), chat.build_vision_model())
    before = _hashes(data_store.local_root())
    state = agent.invoke(
        {"messages": [HumanMessage(job["question"])]},
        config={"configurable": {
            "thread_id": job["thread_id"], "session_id": job["thread_id"], "notebook_id": "eval",
            "source_slugs": [slug], "unindexed_slugs": unindexed, "source_note": chat.source_note([row], unindexed),
            "mode": job.get("mode", "qa"),  # QA mode cannot start diagrams or demos
        }, "metadata": {"eval_case": job["case"]}},
    )
    messages = state["messages"]
    answer = next((str(m.text) for m in reversed(messages) if m.type == "ai" and not m.tool_calls), "")
    stats = _agent_stats(state)
    return {
        "answer": answer,
        "cited": chat._cited_refs(answer),
        "retrieved": list(chat._hits_by_ref(messages)),
        "send_backs": sum(m.type == "human" and is_feedback(m) for m in messages),
        "expected_model": CHAT_MODEL.split(":")[0],
        "modified_inputs": _modified(before),
        **stats,
    }


def _read_image(png: bytes) -> str:
    """The text drawn in the image, as a vision model copies it out."""
    from langchain_core.messages import HumanMessage
    from langchain_openrouter import ChatOpenRouter

    url = "data:image/png;base64," + base64.b64encode(png).decode()
    reader = ChatOpenRouter(model=IMAGE_READER_MODEL, temperature=0, max_tokens=16_000, max_retries=2)
    text = str(reader.invoke([HumanMessage(content=[
        {"type": "text", "text": IMAGE_READER_PROMPT}, {"type": "image_url", "image_url": {"url": url}},
    ])]).text).strip()
    if not text:
        logging.getLogger(__name__).warning("[image_reader] returned no text, so the drawn text is not checked")
    return text


def infographic(job: dict) -> dict:
    """The whole infographic workflow, run as `services.infographic_creation._draw` runs it, without the app's
    database. The shipped image is left in the workspace as infographic.png."""
    from podcast_generation import data_store, settings
    from podcast_generation.agents.content_specialists.utils import get_book_path
    from podcast_generation.agents.visual_specialists.infographic_workflow import (
        infographic_gen as workflow,
    )
    from podcast_generation.services import infographic_creation

    slug = get_book_path(job["book_title"])
    before = _hashes(data_store.local_root())
    state = {"user_instruction": job.get("instruction", ""), "source_title": [slug],
             "image_aspect_ratio": job["aspect_ratio"]}
    config = {"configurable": {"thread_id": job["thread_id"]}, "metadata": {"eval_case": job["case"]},
              "recursion_limit": 3 * workflow.MAX_REVIEW_ATTEMPTS + 10}
    final: dict = {}
    passes = []  # what the critic said after every draw
    for update in workflow.get_image_gen_workflow().stream(state, config=config, stream_mode="updates"):
        for node, changes in update.items():
            final.update(changes or {})
            if node == "image_critic":
                passes.append({k: changes.get(k) for k in ("status", "average_score", "rubric_scores", "feedback")})

    image_text, size = "", None
    drawn = settings.project_path(final["img_path"]) if final.get("img_path") else None
    if drawn and drawn.is_file():
        shutil.copyfile(drawn, settings.PROJECT_ROOT / "infographic.png")
        png = drawn.read_bytes()
        size = struct.unpack(">II", png[16:24]) if png.startswith(b"\x89PNG") else None
        image_text = _read_image(png)
    return {
        "image_written": bool(drawn and drawn.is_file()), "size": size, "image_text": image_text,
        "title": final.get("title", ""), "brief": final.get("brief"), "prompt": final.get("prompt_w_context", ""),
        "review": infographic_creation._review_summary(final, workflow), "passes": passes,
        "modified_inputs": _modified(before),
    }


STAGES = {"check": check, "planner": planner, "prepare": prepare, "expert": expert, "drafter": drafter,
          "judges": judges, "director": director, "report": report, "qa": qa,
          "infographic": infographic}


def main(home: Path) -> None:
    job = json.loads((home / "job.json").read_text(encoding="utf-8"))
    _assert_isolated(home)

    import opik

    from podcast_generation.services import llm_usage

    warnings = _Warnings()
    logging.getLogger().addHandler(warnings)
    cost = llm_usage.CostCallback()
    started = time.monotonic()
    try:
        with llm_usage.charging(cost):
            result = STAGES[job["stage"]](job)
    except Exception:  # noqa: BLE001 - reported in the result
        traceback.print_exc()
        result = {"error": traceback.format_exc(limit=5)}
    llm_usage.settle(cost)
    result |= {"cost_usd": cost.total, "seconds": time.monotonic() - started, "warnings": warnings.messages}
    (home / "result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    opik.flush_tracker()


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
