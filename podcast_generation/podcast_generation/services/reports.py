"""Reports: written documents (tables, callouts, diagrams) made from the sources a user has selected.

A report is made in the background by the report writer agent and stored whole as markdown in the `reports` table.
Unlike an episode there is no approval step, so it does not use the `jobs` table: a row goes from `running` to `done`
or `failed`, and the UI polls the list.

The report formats are the markdown files in `agents/report_specialists/formats/`, in the same shape as the episode
formats, so they are read with `formats.load_formats` from their own folder.

Reports carry no citations: the report is stored as the model wrote it, tidied by `_clean_report`.
"""
import asyncio
import logging
import re
import time
from functools import cache
from pathlib import Path

from langchain_core.messages import AIMessage

from podcast_generation.book_preprocessing.digest import digest_book_sync

from . import chat, db, formats, generation, llm_usage, notebooks, sources

log = logging.getLogger(__name__)

REPORT_FORMATS_DIR = Path(__file__).resolve().parents[1] / "agents" / "report_specialists" / "formats"
MAX_INSTRUCTIONS = formats.MAX_INSTRUCTIONS  # characters, for the custom instructions and the description
_TITLE_MAX_CHARS = 120  # the max_length the API enforces on titles (api/routes.py)

# The columns of a report in a list: everything but the (large) content.
_LIST_COLUMNS = "id, notebook_id, title, format, source_slugs, status, error, created_at"


class ReportError(Exception):
    """A request the user can fix (unknown source, source still processing, bad format); `status_code` is the HTTP status."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


# --- formats ----------------------------------------------------------------------------------

@cache
def _report_formats() -> dict[str, formats.Format]:
    return formats.load_formats(REPORT_FORMATS_DIR)


def list_report_formats() -> list[dict]:
    """The report formats the UI offers (no agent instructions: just what it shows)."""
    return [f.summary() for f in sorted(_report_formats().values(), key=lambda f: (f.order, f.id))]


def get_report_format(format_id: str | None) -> formats.Format:
    """The named report format; the default one when none is named."""
    known = _report_formats()
    if not format_id:
        return next(f for f in known.values() if f.default)
    try:
        return known[format_id]
    except KeyError:
        raise ReportError(f"Unknown format '{format_id}'. Choose one of: {', '.join(sorted(known))}.", 422) from None


def resolve_request(format_id: str | None, instructions: str | None, description: str | None) -> tuple[formats.Format, str, str]:
    """Check a request: (the format, the custom instructions trimmed, the description of the report trimmed).

    The description is only for a format that needs one (Create your own): it is required there and dropped elsewhere."""
    fmt = get_report_format(format_id)
    text = (instructions or "").strip()
    if len(text) > MAX_INSTRUCTIONS:
        raise ReportError(f"Keep the custom instructions under {MAX_INSTRUCTIONS} characters ({len(text)} given).", 422)
    described = (description or "").strip() if fmt.needs_description else ""
    if fmt.needs_description and not described:
        raise ReportError(f"The {fmt.label} format needs a description of the report you want.", 422)
    if len(described) > MAX_INSTRUCTIONS:
        raise ReportError(f"Keep the description under {MAX_INSTRUCTIONS} characters ({len(described)} given).", 422)
    return fmt, text, described


def compose_brief(fmt: formats.Format, instructions: str = "", description: str = "") -> str | None:
    """The "Report brief" appended to the writer's prompt for this run (prompt.md ends by pointing at it).

    `formats.compose_brief` builds it — the format body, then the user's description (Create your own) and the
    custom instructions, each under its own heading — with the report wording of the "how to read this" note."""
    return formats.compose_brief(fmt, instructions, description, kind="report")


# --- reports (the table) ----------------------------------------------------------------------

def get_report(report_id: str) -> dict | None:
    return db.one("SELECT * FROM reports WHERE id = ?", [report_id])


def require_report(report_id: str) -> dict:
    report = get_report(report_id)
    if report is None:
        raise ReportError("No such report.", 404)
    return report


def list_reports(notebook_id: str, limit: int = 50) -> list[dict]:
    """The notebook's reports, newest first, without their content: the Studio panel polls this while one is running,
    and a full report is tens of kilobytes. The content comes from `require_report` when the user opens one."""
    return db.query(
        f"SELECT {_LIST_COLUMNS} FROM reports WHERE notebook_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
        [notebook_id, limit],
    )


def delete_report(report_id: str) -> None:
    """Remove a finished or failed report. One that is still being made is refused: the background task would write
    its result into a row that no longer exists."""
    if require_report(report_id)["status"] == "running":
        raise ReportError("A report that is still being made cannot be deleted. Wait for it to finish.", 409)
    db.execute("DELETE FROM reports WHERE id = ?", [report_id])


def _set(report_id: str, **fields) -> None:
    db.update("reports", "id", report_id, **fields)


def recover_interrupted() -> None:
    """Reports that were running when the server stopped cannot continue: they are marked failed.

    (A report has no approval step, so unlike a job none is left waiting.)"""
    db.execute(
        "UPDATE reports SET status = 'failed', error = ? WHERE status = 'running'",
        ["Interrupted by a server restart. Start it again."],
    )


# --- generate ---------------------------------------------------------------------------------

def _busy_with(slugs: list[str]) -> bool:
    """Whether a run that is going right now already uses any of these sources, as an episode or as a report.

    An episode that is only waiting for the user's approval does not count: that can take days, and it is not using the
    source meanwhile (a source's digest is built under a lock, so a report and an episode never build it twice)."""
    wanted = set(slugs)
    for job in db.query("SELECT * FROM jobs WHERE kind = 'generate' AND status = 'running'"):
        if wanted & set(generation.run_sources(job)):  # run_sources covers combined episodes
            return True
    for report in db.query("SELECT source_slugs FROM reports WHERE status = 'running'"):
        if wanted & set(report["source_slugs"]):  # a JSON column: already decoded to a list
            return True
    return False


def start_report(notebook_id: str, slugs: list[str], format_id: str | None = None,
                 instructions: str | None = None, description: str | None = None) -> tuple[dict, formats.Format, str, str]:
    """Register a report from one source, or from several at once, as `running`.

    Returns (the new row, the format, the instructions, the description): the last three are not stored, so the caller
    passes them on to `run_report`. The real title is taken from the report's own heading when it is done."""
    notebooks.require_notebook(notebook_id)
    fmt, instructions, description = resolve_request(format_id, instructions, description)
    slugs = list(dict.fromkeys(slugs))  # the same source ticked twice is still one source
    if not slugs:
        raise ReportError("Select at least one source.", 422)
    rows = []
    for slug in slugs:
        src = sources.get_source(slug)
        if src is None:
            raise ReportError("Unknown source.", 404)
        if src["status"] != "ready":
            raise ReportError(f"'{src['title']}' has not finished processing yet.", 409)
        rows.append(src)
    if any(r["notebook_id"] != notebook_id for r in rows):
        raise ReportError("Pick sources from this notebook.", 422)
    if _busy_with(slugs):
        raise ReportError(
            "An episode or report is already being made from this source." if len(slugs) == 1
            else "An episode or report is already being made from one of these sources.", 409)
    report = {
        "id": db.new_id(), "notebook_id": notebook_id, "title": ", ".join(r["title"] for r in rows)[:_TITLE_MAX_CHARS],
        "format": fmt.id, "source_slugs": slugs, "status": "running", "content": "", "error": "", "created_at": db.now(),
    }
    db.insert("reports", report)
    notebooks.touch(notebook_id)
    return report, fmt, instructions, description


async def run_report(report_id: str, fmt: formats.Format, instructions: str = "", description: str = "") -> None:
    """Write the report. This is the background task the route spawns, so it never raises: every failure is written
    to the report's row, because nothing else is listening."""
    report = get_report(report_id)
    if report is None:
        log.warning("Report %s no longer exists; nothing to write.", report_id)
        return
    started = time.monotonic()
    cost = llm_usage.CostCallback()
    try:
        with llm_usage.charging(cost):  # the digests, the writer and everything it calls
            await _write_report(report, fmt, instructions, description)
        log.info("Report %s written in %.0f s", report_id, time.monotonic() - started)
    except Exception as exc:  # noqa: BLE001 - recorded on the report for the UI
        log.exception("Report %s failed after %.0f s", report_id, time.monotonic() - started)
        _set(report_id, status="failed", error=str(exc) or type(exc).__name__)
    finally:  # a failed report has cost money too
        await asyncio.to_thread(llm_usage.record, "reports", report_id, cost)


async def _write_report(report: dict, fmt: formats.Format, instructions: str, description: str) -> None:
    """The body of `run_report`: the digests, then the writer, then the stored result. Raises on any failure."""
    report_id = report["id"]
    slugs = report["source_slugs"]
    rows = [row for row in (sources.get_source(slug) for slug in slugs) if row is not None]
    if len(rows) != len(slugs):
        raise ReportError("A source was removed while the report was being made.", 409)
    await _ensure_digests(rows)

    # Built lazily, so importing this module (the API does at startup) does not load the agent and its models.
    from podcast_generation.agents.report_specialists.report_writer.agent import (
        build_report_writer_agent,
        build_report_writer_model,
    )
    from podcast_generation.agents.report_specialists.report_writer.tools import ReportAgentContext

    agent = build_report_writer_agent(build_report_writer_model())
    config = {"configurable": {
        "thread_id": report_id,
        "source_slugs": slugs,  # what the search tools read
        "unindexed_slugs": [r["slug"] for r in rows if not r["indexed"]],  # short transcripts, read whole
        "source_selection": _source_note(rows),
        "user_description": compose_brief(fmt, instructions, description) or "",  # the Report brief
    }}
    state = await agent.ainvoke(
        {"messages": [("user", "Write the report.")]}, config={**config, "metadata": {"job_id": report["id"], "format": fmt.label, "notebook_id": report["notebook_id"], "tags": ["report"]}}, context=ReportAgentContext(book_titles=slugs)
    )
    text = _clean_report(_final_text(state.get("messages", [])))
    if not text:
        raise ReportError("The model returned no report.", 502)
    _set(report_id, status="done", title=_extract_title(text, report["title"]), content=text, error="")


async def _ensure_digests(rows: list[dict]) -> None:
    """Build the digest the writer reads first. A source whose text has not changed since its last digest is skipped
    by `digest_book_sync`, and it builds one source at a time across threads (an episode may be digesting it too)."""
    for row in rows:
        if not row["indexed"]:  # a short transcript: the writer reads the whole text, a digest would only be a lossy copy
            continue
        log.info(await asyncio.to_thread(digest_book_sync, row["title"]))


def _source_note(rows: list[dict]) -> str:
    return chat.source_note(rows, [r["slug"] for r in rows if not r["indexed"]])


# --- the model's output -----------------------------------------------------------------------

def _final_text(messages: list) -> str:
    """The report: the text of the last AI message that is an answer and not a request to call a tool."""
    for message in reversed(messages):
        if isinstance(message, AIMessage) and not message.tool_calls:
            return str(message.text)
    return ""


def _clean_report(text: str) -> str:
    """Tidy what the model returned so the UI can render it as markdown as is."""
    lines = text.strip().splitlines()
    # The whole report wrapped in one ```markdown ... ``` fence (models do this despite the prompt): unwrap it.
    # Only that outer pair goes; a ```mermaid fence inside has a different info string and is left alone.
    if len(lines) >= 2 and re.match(r"^```(markdown|md)$", lines[0].strip(), re.IGNORECASE) and lines[-1].strip() == "```":
        lines = lines[1:-1]
    # Anything before the first `# ` heading (a stray "Here is your report" line) is not part of the report.
    for i, line in enumerate(lines):
        if line.startswith("# "):
            lines = lines[i:]
            break
    return "\n".join(lines).strip()


def _extract_title(markdown: str, fallback: str) -> str:
    """The first `# ` heading as the title: no `#`, no markdown emphasis, no trailing punctuation, capped at
    `_TITLE_MAX_CHARS`. `fallback` (the placeholder title the row was created with) when there is no heading."""
    for line in markdown.splitlines():
        if line.startswith("# "):
            # markdown emphasis off: `*` and ` everywhere, `_` only at the edges (snake_case stays)
            title = line[2:].strip().replace("`", "").replace("*", "").strip("_").strip()
            return title[:_TITLE_MAX_CHARS].rstrip(".,;:!_").strip() or fallback
    return fallback
