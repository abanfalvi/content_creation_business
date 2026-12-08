"""Figures are the diagrams and interactive demos made in the background for the chat agent.

The chat agent calls `make_diagram` or `make_demo` and continues its answer. A row in the `figures` table is `running`
while a creator, a sub-agent working in an E2B sandbox, makes it, and ends as `done` or `failed`. `delivery_message` then
builds a message for the chat agent, which tells the user about it in a follow-up turn: a diagram comes with its picture,
a demo with the creator's note. The browser starts that turn when its poll sees a finished figure that is not delivered
yet. `claim_delivery` makes sure this happens once, however many tabs are open.
"""
import logging
import threading
import time

from langchain_core.messages import HumanMessage

from podcast_generation import data_store

from podcast_generation.agents.visual_specialists.diagram_creator.render import DIAGRAM_DIR

from . import db, llm_usage

log = logging.getLogger(__name__)

KIND_SVG = "svg"
KIND_DEMO = "html"
DEMO_DIR = "demos"  # in the data store, like DIAGRAM_DIR
FIGURE_MARKER = "figure_result"  # additional_kwargs["kind"] of the message that carries a result to the chat agent
MAX_RUNNING_PER_SESSION = 2
MAX_BRIEF_CHARS = 6000
TITLE_MAX_CHARS = 120
RECURSION_LIMIT = 60  # one write-and-check cycle is a few graph steps

_STAGE_OF_TOOL = {
    "write_svg": "Drawing the diagram",
    "edit_svg": "Correcting the diagram",
    "render_svg": "Looking at the render",
    "download_file": "Saving the diagram",
    "write_demo": "Writing the demo",
    "run_demo": "Testing the demo",
}


class FigureError(Exception):
    """A request that cannot be served. `status_code` is the HTTP status."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


# --- the table --------------------------------------------------------------------------------

def get_figure(figure_id: str) -> dict | None:
    return db.one("SELECT * FROM figures WHERE id = ?", [figure_id])


def require_figure(figure_id: str) -> dict:
    figure = get_figure(figure_id)
    if figure is None:
        raise FigureError("No such figure.", 404)
    return figure


def list_figures(session_id: str) -> list[dict]:
    """The chat's figures, oldest first. The chat panel polls this while one is running or waiting for delivery."""
    return db.query("SELECT * FROM figures WHERE session_id = ? ORDER BY created_at, rowid", [session_id])


def public(figure: dict) -> dict:
    """A figure as the browser gets it."""
    done = figure["status"] == "done"
    return {
        "id": figure["id"], "kind": figure["kind"], "title": figure["title"], "status": figure["status"],
        "stage": figure["stage"], "error": figure["error"], "delivered": figure["delivered_at"] is not None,
        "url": f"/api/figures/{figure['id']}/file" if done else None,
    }


def _set(figure_id: str, **fields) -> None:
    db.update("figures", "id", figure_id, **fields)


def start_figure(session_id: str, notebook_id: str | None, title: str, brief: str, figure_id: str,
                 kind: str = KIND_SVG) -> tuple[dict, bool]:
    """Register a figure as `running`. The caller then calls `launch`. A repeated `figure_id`, from the same tool call run
    twice, returns the existing row and `False`."""
    if (existing := get_figure(figure_id)) is not None:
        return existing, False
    brief = brief.strip()
    if not brief:
        raise FigureError("The brief is empty. Say what the figure must show.", 422)
    if len(brief) > MAX_BRIEF_CHARS:
        raise FigureError(f"Keep the brief under {MAX_BRIEF_CHARS} characters. It has {len(brief)}.", 422)
    running = db.one("SELECT COUNT(*) AS n FROM figures WHERE session_id = ? AND status = 'running'", [session_id])["n"]
    if running >= MAX_RUNNING_PER_SESSION:
        raise FigureError(f"{running} figures are already being made for this chat. Wait for one to finish.", 409)
    figure = {
        "id": figure_id, "notebook_id": notebook_id, "session_id": session_id, "kind": kind,
        "title": " ".join(title.split())[:TITLE_MAX_CHARS] or ("Diagram" if kind == KIND_SVG else "Demo"),
        "prompt": brief, "stage": "Starting",
        "notes": "", "status": "running", "content": "", "error": "", "created_at": db.now(),
    }
    db.insert("figures", figure)
    return get_figure(figure["id"]), True


def launch(figure_id: str) -> threading.Thread:
    """Make the figure in its own worker thread. It takes a minute or more, and the chat turn does not wait for it."""
    thread = threading.Thread(target=generate_figure, args=(figure_id,), name=f"figure-{figure_id}", daemon=True)
    thread.start()
    return thread


def recover_interrupted() -> None:
    """Mark as failed the figures that were running when the server stopped. The chat agent is told, as for any other
    failure."""
    db.execute(
        "UPDATE figures SET status = 'failed', stage = '', error = ? WHERE status = 'running'",
        ["Interrupted by a server restart."],
    )


def running_note(session_id: str) -> str:
    """A prompt note that names the figures still being made, so the chat agent does not start them again."""
    names = [f'the {_noun(f["kind"])} "{f["title"]}"' for f in list_figures(session_id) if f["status"] == "running"]
    if not names:
        return ""
    return (
        "# Figures being made\n"
        f"These are still being made in the background: {', '.join(names)}. Do not start them again. "
        "You will receive a message when each one is ready."
    )


def _noun(kind: str) -> str:
    return "interactive demo" if kind == KIND_DEMO else "diagram"


# --- delivery to the chat agent ---------------------------------------------------------------

def claim_delivery(figure_id: str) -> dict | None:
    """Claim the delivery of a finished or failed figure. Returns the figure to the one caller that gets the claim. Returns
    None if the figure is still being drawn, already claimed or already delivered."""
    changed = db.execute(
        "UPDATE figures SET delivered_at = ? WHERE id = ? AND status != 'running' AND delivered_at IS NULL",
        [db.now(), figure_id],
    )
    return get_figure(figure_id) if changed else None


def release_delivery(figure_id: str) -> None:
    """Release the claim after a failed delivery turn, so the figure can be delivered again."""
    db.execute("UPDATE figures SET delivered_at = NULL WHERE id = ?", [figure_id])


def read_content(figure: dict) -> str:
    """The finished figure's file: the SVG or the HTML."""
    return data_store.read_text(figure["content"])


def delivery_message(figure: dict) -> HumanMessage:
    """The message the chat agent receives when a figure ends. A finished diagram comes with the creator's note and the
    picture, a finished demo with the note only. A failed figure comes with the error."""
    blocks: list[dict] = []
    if figure["status"] != "done":
        text = _failed_text(figure)
    elif figure["kind"] == KIND_DEMO:
        text = (
            f'[demo ready] The interactive demo "{figure["title"]}", which you started earlier in this conversation, has been '
            "built and runs without errors. This message comes from the app, not from the user. "
            "Tell the user that it is ready, explain what it is about from the passages you retrieved earlier, with "
            "citations, and say what they can try in it, based on the note below. "
            "The user sees the demo right above your reply and can use it there. You have not seen it, so do not describe "
            "how it looks or what it does beyond the note. Do not search the sources, or end with an offer or a suggestion."
        )
        text += _note_of(figure, "demo")
    else:
        from podcast_generation.agents.visual_specialists.diagram_creator.render import image_block, svg_to_png

        text = (
            f'[figure ready] The diagram "{figure["title"]}", which you started earlier in this conversation, has been drawn. '
            "This message comes from the app, not from the user. The picture is attached. "
            "Tell the user that it is ready and explain what it is about: what you see in the picture, backed by the "
            "passages you retrieved earlier, with citations. "
            "The user sees the diagram right above your reply. Do not repeat its labels at length, add claims that "
            "those passages do not support, search the sources, or end with an offer or a suggestion."
        )
        text += _note_of(figure, "diagram")
        try:
            blocks = [image_block(svg_to_png(read_content(figure)))]
        except Exception:  # noqa: BLE001 - the user still gets the card, but the agent cannot see the picture
            log.warning("Could not render figure %s for the chat agent", figure["id"], exc_info=True)
            text += "\n\nThe picture could not be attached to this message, so do not describe the picture itself."
    return HumanMessage(
        content=[{"type": "text", "text": text}, *blocks],
        id=f"figure-{figure['id']}",  # one message id per figure, so the thread cannot hold it twice
        additional_kwargs={"kind": FIGURE_MARKER, "figure_id": figure["id"]},
    )


def _note_of(figure: dict, what: str) -> str:
    note = figure["notes"].strip()
    return f"\n\nThe {what} creator's note about it: {note}" if note else ""


def _failed_text(figure: dict) -> str:
    demo = figure["kind"] == KIND_DEMO
    marker, verb = ("[demo failed]", "built") if demo else ("[figure failed]", "drawn")
    return (
        f'{marker} The {_noun(figure["kind"])} "{figure["title"]}", which you started earlier in this conversation, could '
        f"not be {verb}. The error was: {figure['error'] or 'unknown error'}. This message comes from the app, not from the "
        "user. Tell the user in a sentence or two and offer to try again, perhaps with a simpler description."
    )


def is_delivery(message) -> bool:
    return isinstance(message, HumanMessage) and message.additional_kwargs.get("kind") == FIGURE_MARKER


# --- making them ------------------------------------------------------------------------------

def generate_figure(figure_id: str) -> None:
    """Make the figure. This blocks for a minute or more, so run it in a worker thread. It never raises. It writes every
    failure to the row, because the chat agent is told about the figure from that row."""
    figure = get_figure(figure_id)
    if figure is None:
        log.warning("Figure %s no longer exists; nothing to make.", figure_id)
        return
    started = time.monotonic()
    cost = llm_usage.CostCallback()  # the figure's model calls count toward the cost of the chat that asked for it
    try:
        with llm_usage.charging(cost):
            (_build_demo if figure["kind"] == KIND_DEMO else _draw)(figure)
        log.info("Figure %s made in %.0f s", figure_id, time.monotonic() - started)
    except Exception as exc:  # noqa: BLE001 - recorded on the row
        log.exception("Figure %s failed after %.0f s", figure_id, time.monotonic() - started)
        _set(figure_id, status="failed", stage="", error=str(exc) or type(exc).__name__)
    finally:
        llm_usage.record("sessions", figure["session_id"], cost)  # a failed run has cost money too
        if get_figure(figure_id) is None:  # the chat was deleted during the run, so remove the file
            _remove_file(_file_of(figure))


def _file_of(figure: dict) -> str:
    """Where the figure's file is kept in the data store."""
    if figure["kind"] == KIND_DEMO:
        return f"{DEMO_DIR}/{figure['id']}.html"
    return f"{DIAGRAM_DIR}/{figure['id']}.svg"  # the diagram creator's download tool names it after the thread id


def _stage_of(values: dict, default: str) -> str:
    """What the creator is doing, based on the last message of its run."""
    messages = values.get("messages") or []
    last = messages[-1] if messages else None
    for call in getattr(last, "tool_calls", None) or []:
        if call["name"] in _STAGE_OF_TOOL:
            return _STAGE_OF_TOOL[call["name"]]
    return default


def _run_creator(agent, figure: dict, sandbox_id: str) -> dict:
    """Run a creator agent on the figure's brief, keeping the row's stage up to date. Returns the final state."""
    figure_id = figure["id"]
    default = "Writing the demo" if figure["kind"] == KIND_DEMO else "Drawing the diagram"
    state = {"messages": [HumanMessage(figure["prompt"])], "sandboxId": sandbox_id, "gate_attempts": 0}
    config = {
        "configurable": {"thread_id": figure_id},  # the downloaded diagram is named after it
        "metadata": {"job_id": figure_id, "notebook_id": figure["notebook_id"], "tags": ["figure", figure["kind"]]},
        "recursion_limit": RECURSION_LIMIT,
    }
    final: dict = {}
    shown = ""
    for final in agent.stream(state, config, stream_mode="values"):
        stage = _stage_of(final, default)
        if stage != shown:
            shown = stage
            _set(figure_id, stage=stage)
    return final


def _notes_of(final: dict) -> str:
    """The creator's closing message."""
    last = (final.get("messages") or [None])[-1]
    return str(getattr(last, "text", "") or "").strip() if getattr(last, "type", "") == "ai" else ""


def _draw(figure: dict) -> None:
    """Run the diagram creator, keep its SVG and write the result. Raises on any failure."""
    # Imported here so that importing this module at API startup does not load the models and the sandbox client.
    from podcast_generation.agents.visual_specialists import utils as sandboxes
    from podcast_generation.agents.visual_specialists.diagram_creator import agent as creator
    from podcast_generation.agents.visual_specialists.diagram_creator import tools as creator_tools

    figure_id = figure["id"]
    if not creator_tools._verify_e2b_connection("E2B_API_KEY"):
        raise FigureError("Diagrams are drawn in an E2B sandbox, and the E2B_API_KEY is not set.", 503)
    _set(figure_id, stage="Opening the sandbox")
    # One sandbox for the whole run, created and killed here. The tools only connect to it.
    sandbox = sandboxes.create_sandbox(figure_id)
    try:
        agent = creator.build_diagram_creator_agent(creator.build_diagram_creator_model())
        final = _run_creator(agent, figure, sandbox.sandbox_id)
    finally:
        sandboxes.kill_sandbox(sandbox.sandbox_id)

    local = final.get("local_svg_path")
    if not local:
        raise FigureError("The diagram creator did not save a diagram.", 502)
    # The creator's guardrail gives up after a few attempts and keeps what it has, so check the file again.
    problem = creator.final_svg_gate(data_store.read_text(local))
    if problem:
        raise FigureError(f"The diagram creator could not produce a valid SVG. {problem}", 502)
    _set(figure_id, status="done", stage="", error="", content=local, notes=_notes_of(final))


def _build_demo(figure: dict) -> None:
    """Run the demo creator and keep the HTML if it passes the render check. Raises on any failure."""
    from podcast_generation.agents.visual_specialists import utils as sandboxes
    from podcast_generation.agents.visual_specialists.demo_creator import agent as creator
    from podcast_generation.agents.visual_specialists.demo_creator import tools as creator_tools

    figure_id = figure["id"]
    if not creator_tools._verify_e2b_connection("E2B_API_KEY"):
        raise FigureError("Demos are built in an E2B sandbox, and the E2B_API_KEY is not set.", 503)
    _set(figure_id, stage="Opening the sandbox")
    sandbox = sandboxes.create_sandbox(figure_id, demo=True)
    try:
        agent = creator.build_demo_creator_agent(creator.build_demo_creator_model())
        final = _run_creator(agent, figure, sandbox.sandbox_id)
        # The file lives only in the sandbox, so it is read and checked before the sandbox is stopped.
        html_path = final.get("html_path")
        if not html_path:
            raise FigureError("The demo creator did not write a demo.", 502)
        html = creator_tools.read_demo(sandbox, html_path)
        # The creator's guardrail gives up after a few attempts, so keep only a version that has passed the check.
        if creator_tools.sha(html) != final.get("passed_sha"):
            passed, report = creator_tools.run_demo_check(sandbox, html_path)
            if not passed:
                raise FigureError(f"The demo creator could not produce a demo that runs without errors. {report[:500]}", 502)
    finally:
        sandboxes.kill_sandbox(sandbox.sandbox_id)

    data_store.write_text(_file_of(figure), html)
    _set(figure_id, status="done", stage="", error="", content=_file_of(figure), notes=_notes_of(final))


# --- removing ---------------------------------------------------------------------------------

def _remove_file(rel: str) -> None:
    try:
        data_store.remove(rel)
    except Exception:  # noqa: BLE001 - a file that cannot be removed must not block removing the row
        log.warning("Could not remove %s", rel)


def delete_figures(where: str, key: str) -> None:
    """Remove the figures of a chat or a notebook, with their files. `where` is 'session_id' or 'notebook_id'."""
    assert where in ("session_id", "notebook_id")
    for figure in db.query(f"SELECT id, content FROM figures WHERE {where} = ?", [key]):
        if figure["content"]:
            _remove_file(figure["content"])
    db.execute(f"DELETE FROM figures WHERE {where} = ?", [key])
