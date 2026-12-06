"""Infographics: one image made from the sources a user has selected.

An infographic is made in the background by the infographic workflow (a brief writer that fixes the facts, a prompt
writer that designs the picture from them, an image generator and a strict critic that sends the image back for another pass until it clears the rubric). Like a report it has no approval step,
so it does not use the `jobs` table: a row goes from `running` to `done` or `failed`, and the UI polls the list while
`stage` says what the run is doing.

The finished image is copied into the data store at `infographics/<id>.png`, so it is kept with the rest of the data
(and in the bucket when the store is remote). It starts out titled with its sources' names; the prompt writer then names it. The brief and the prompt the image was
drawn from are kept on the row, so a later redraw or edit can start from them. The attempts the workflow drew in the tmp folder are removed.
"""
import logging
import time
from pathlib import Path

from podcast_generation import data_store
from podcast_generation.settings import project_path

# Only the light state module is imported here: the workflow itself (models, vector store) loads on the first run.
from podcast_generation.agents.visual_specialists.infographic_workflow.state import ASPECT_RATIOS, DEFAULT_ASPECT_RATIO

from . import db, llm_usage, notebooks, sources

log = logging.getLogger(__name__)

STORE_DIR = "infographics"  # under the data store's root
MAX_INSTRUCTION_CHARS = 1000  # the steering is a hint; the prompt writer decides the rest
_TITLE_MAX_CHARS = 120  # the max_length the API enforces on titles (api/routes.py)

# What the Studio panel says while a node of the workflow runs.
_STAGE_AFTER = {  # the stage that starts when the node on the left has finished
    "brief_writing": "Writing the image prompt",
    "prompt_contextualization": "Drawing the infographic",
    "image_generation": "Reviewing the image",
    "prompt_revision": "Redrawing from the review",
}


class InfographicError(Exception):
    """A request the user can fix (unknown source, source still processing, bad ratio); `status_code` is the HTTP status."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


# --- infographics (the table) -----------------------------------------------------------------

def get_infographic(infographic_id: str) -> dict | None:
    return db.one("SELECT * FROM infographics WHERE id = ?", [infographic_id])


def require_infographic(infographic_id: str) -> dict:
    infographic = get_infographic(infographic_id)
    if infographic is None:
        raise InfographicError("No such infographic.", 404)
    return infographic


def list_infographics(notebook_id: str, limit: int = 50) -> list[dict]:
    """The notebook's infographics, newest first: the Studio panel polls this while one is running."""
    return db.query(
        "SELECT * FROM infographics WHERE notebook_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
        [notebook_id, limit],
    )


def remove_image(infographic: dict) -> None:
    """Delete the stored image of an infographic (nothing happens when it never got one)."""
    path = infographic.get("img_path")
    if not path:
        return
    try:
        data_store.remove(data_store.relpath(path))
    except Exception:  # noqa: BLE001 - a file that cannot be removed must not block removing the row
        log.warning("Could not remove %s of infographic %s", path, infographic.get("id"))


def delete_infographic(infographic_id: str) -> None:
    """Remove a finished or failed infographic and its image. One that is still being made is refused: the background
    task would write its result into a row that no longer exists."""
    infographic = require_infographic(infographic_id)
    if infographic["status"] == "running":
        raise InfographicError("An infographic that is still being made cannot be deleted. Wait for it to finish.", 409)
    remove_image(infographic)
    db.execute("DELETE FROM infographics WHERE id = ?", [infographic_id])


def _set(infographic_id: str, **fields) -> None:
    db.update("infographics", "id", infographic_id, **fields)


def recover_interrupted() -> None:
    """Infographics that were running when the server stopped cannot continue: they are marked failed."""
    db.execute(
        "UPDATE infographics SET status = 'failed', stage = '', error = ? WHERE status = 'running'",
        ["Interrupted by a server restart. Start it again."],
    )


# --- generate ---------------------------------------------------------------------------------

def start_infographic_generation(notebook_id: str, slugs: list[str], aspect_ratio: str | None = None,
                                 instruction: str | None = None) -> dict:
    """Register an infographic from one source, or from several at once, as `running`; the caller then spawns
    `generate_infographic`. The instruction is only steering for the prompt writer, so it is optional."""
    notebooks.require_notebook(notebook_id)
    aspect_ratio = aspect_ratio or DEFAULT_ASPECT_RATIO
    if aspect_ratio not in ASPECT_RATIOS:
        raise InfographicError(f"Unknown shape '{aspect_ratio}'. Choose one of: {', '.join(ASPECT_RATIOS)}.", 422)
    instruction = (instruction or "").strip()
    if len(instruction) > MAX_INSTRUCTION_CHARS:
        raise InfographicError(f"Keep the instructions under {MAX_INSTRUCTION_CHARS} characters ({len(instruction)} given).", 422)
    slugs = list(dict.fromkeys(slugs))  # the same source ticked twice is still one source
    if not slugs:
        raise InfographicError("Select at least one source.", 422)
    rows = []
    for slug in slugs:
        src = sources.get_source(slug)
        if src is None:
            raise InfographicError("Unknown source.", 404)
        if src["status"] != "ready":
            raise InfographicError(f"'{src['title']}' has not finished processing yet.", 409)
        rows.append(src)
    if any(r["notebook_id"] != notebook_id for r in rows):
        raise InfographicError("Pick sources from this notebook.", 422)
    infographic = {
        "id": db.new_id(), "notebook_id": notebook_id, "title": ", ".join(r["title"] for r in rows)[:_TITLE_MAX_CHARS],
        "aspect_ratio": aspect_ratio, "instruction": instruction, "source_slugs": slugs, "status": "running",
        "stage": "Reading the sources", "img_path": "", "error": "", "created_at": db.now(),
    }
    db.insert("infographics", infographic)
    notebooks.touch(notebook_id)
    return get_infographic(infographic["id"])  # the row as stored, with its defaults


def generate_infographic(infographic_id: str) -> None:
    """Draw the infographic. Blocking (it takes minutes: run it in a worker thread). It is the background task the
    route spawns, so it never raises: every failure is written to the row, because nothing else is listening."""
    infographic = get_infographic(infographic_id)
    if infographic is None:
        log.warning("Infographic %s no longer exists; nothing to draw.", infographic_id)
        return
    started = time.monotonic()
    cost = llm_usage.CostCallback()  # the prompt writer, the generator and the critic's calls
    try:
        with llm_usage.charging(cost):
            _draw(infographic)
        log.info("Infographic %s drawn in %.0f s", infographic_id, time.monotonic() - started)
    except Exception as exc:  # noqa: BLE001 - recorded on the row for the UI
        log.exception("Infographic %s failed after %.0f s", infographic_id, time.monotonic() - started)
        _set(infographic_id, status="failed", stage="", error=str(exc) or type(exc).__name__)
    finally:  # a failed run has cost money too
        llm_usage.record("infographics", infographic_id, cost)


def _draw(infographic: dict) -> None:
    """The body of `generate_infographic`: run the workflow, store the image, write the result. Raises on any failure."""
    # Built lazily, so importing this module (the API does at startup) does not load the models and the vector store.
    from podcast_generation.agents.visual_specialists.infographic_workflow import infographic_gen as workflow

    infographic_id = infographic["id"]
    _set(infographic_id, stage="Drafting the brief")
    state = {
        "user_instruction": infographic["instruction"], "source_title": infographic["source_slugs"],
        "image_aspect_ratio": infographic["aspect_ratio"],
    }
    config = {
        "configurable": {"thread_id": infographic_id},
        "metadata": {"job_id": infographic_id, "notebook_id": infographic["notebook_id"], "tags": ["infographic"]},
        "recursion_limit": 3 * workflow.MAX_REVIEW_ATTEMPTS + 10,  # a pass is a draw and a review
    }
    final: dict = {}
    attempts: set[str] = set()  # every file the workflow drew: the shipped one is copied, all are cleaned up
    for update in workflow.get_image_gen_workflow().stream(state, config=config, stream_mode="updates"):
        for node, changes in update.items():
            changes = changes or {}
            final.update(changes)
            if changes.get("img_path"):
                attempts.add(changes["img_path"])
            fields = {"stage": _stage_after(node, changes)}
            if changes.get("title"):  # the prompt writer's name for it replaces the sources' names at once
                fields["title"] = changes["title"][:_TITLE_MAX_CHARS]
            _set(infographic_id, **fields)

    img_path = final.get("img_path")
    if not img_path or not project_path(img_path).is_file():
        raise InfographicError("The image generator returned no image.", 502)
    rel = f"{STORE_DIR}/{infographic_id}.png"
    data_store.copy_into_store(project_path(img_path), rel)
    _set(
        infographic_id, status="done", stage="", error="", img_path=str(data_store.local_path(rel)),
        review=_review_summary(final, workflow), brief=final.get("brief"),
        drawing_prompt=final.get("prompt_w_context") or "",  # the writer's prompt, without a review's feedback
    )
    for path in attempts:
        try:
            Path(project_path(path)).unlink(missing_ok=True)
        except OSError:
            log.warning("Could not remove the attempt %s of infographic %s", path, infographic_id)


def _stage_after(node: str, changes: dict) -> str:
    """What the run does next, for the Studio panel, once `node` has finished."""
    if node == "image_critic" and changes.get("status") == "needs_revision":
        return f"Rewriting the prompt from the review (pass {changes.get('review_attempts', 0) + 1})"
    return _STAGE_AFTER.get(node, "Finishing")


def _review_summary(final: dict, workflow) -> dict:
    """What the viewer shows about the critic's verdict: the scores, whether the image cleared the bar, how many passes
    it took. An image shipped unreviewed (the critic was unavailable) has no scores."""
    scores = final.get("rubric_scores") or {}
    if not scores:
        return {"reviewed": False, "attempts": final.get("review_attempts", 1), "scores": {}, "average": None, "passed": None}
    # (When the passes ran out the workflow ships the best attempt and puts that attempt's scores here.)
    average, reasons = workflow.rubric_failures(scores)
    return {
        "reviewed": True, "attempts": final.get("review_attempts", 1), "scores": scores,
        "average": round(final.get("average_score", average), 2), "passed": not reasons,
    }
