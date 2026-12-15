import asyncio
import json
from pathlib import Path
from typing import Annotated, Awaitable, Callable, Literal

from fastapi import APIRouter, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, StringConstraints

from podcast_generation import data_store
from podcast_generation.agents.visual_specialists.demo_creator.demo_launch_script import DEMO_POLICY
from podcast_generation.services import (
    chat,
    figures,
    formats,
    generation,
    infographic_creation,
    llm_usage,
    notebooks,
    preferences,
    reports,
    sources,
)
from podcast_generation.settings import MAX_UPLOAD_BYTES

router = APIRouter(prefix="/api")

# A user-chosen name for a notebook or a chat: surrounding spaces are dropped, and it cannot end up empty.
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]

# Background work started by a request. Tasks are only weakly referenced by the loop, so hold them here.
_tasks: set[asyncio.Task] = set()

# To protect the ongoing task against garbage collection
def spawn(coro: Awaitable) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def in_thread(fn: Callable, *args) -> Awaitable:
    return asyncio.to_thread(fn, *args)


@router.get("/health")
def health():
    return {"status": "ok"}


# --- notebooks -------------------------------------------------------------------------------

class NotebookCreate(BaseModel):
    title: Title | None = None


class TitleRequest(BaseModel):
    title: Title


@router.get("/notebooks")
def list_notebooks():
    return notebooks.list_notebooks()


@router.post("/notebooks", status_code=201)
def create_notebook(body: NotebookCreate | None = None):
    return notebooks.create_notebook(body.title if body else None)


@router.get("/notebooks/{notebook_id}")
def get_notebook(notebook_id: str):
    return notebooks.require_notebook(notebook_id)


@router.patch("/notebooks/{notebook_id}")
def rename_notebook(notebook_id: str, body: TitleRequest):
    return notebooks.rename_notebook(notebook_id, body.title)


@router.get("/notebooks/{notebook_id}/llm-usage")
def notebook_llm_usage(notebook_id: str):
    """What the model calls behind each chat, report and episode of the notebook have cost, in USD."""
    notebooks.require_notebook(notebook_id)
    return llm_usage.notebook_costs(notebook_id)


@router.delete("/notebooks/{notebook_id}", status_code=204)
async def delete_notebook(notebook_id: str, request: Request):
    """Delete a notebook with its sources, chats and episodes. Refused while something in it is still running."""
    notebooks.ensure_deletable(notebook_id)  # before removing anything: 404 if unknown, 409 if busy
    engine = _engine(request)
    for session in chat.list_sessions(notebook_id):
        await engine.delete_thread(session["id"])  # the conversation history, kept in the checkpoint database
    await in_thread(notebooks.delete_notebook, notebook_id)


# --- sources ---------------------------------------------------------------------------------

@router.get("/notebooks/{notebook_id}/sources")
def list_sources(notebook_id: str):
    notebooks.require_notebook(notebook_id)
    return sources.list_sources(notebook_id)


@router.post("/notebooks/{notebook_id}/sources")
async def upload_sources(notebook_id: str, files: list[UploadFile]):
    """Add one or more PDFs to a notebook. Each is validated now and preprocessed in the background."""
    notebooks.require_notebook(notebook_id)
    if not files:
        raise HTTPException(400, "No files were uploaded.")
    results = []
    for upload in files:
        name = upload.filename or "upload.pdf"
        try:
            # Read one byte past the limit so an oversized file is refused without being loaded whole.
            source = sources.create_source(notebook_id, name, await upload.read(MAX_UPLOAD_BYTES + 1))
        except sources.SourceError as exc:
            results.append({"filename": name, "source": None, "error": str(exc)})
            continue
        spawn(in_thread(sources.ingest, source["slug"]))
        results.append({"filename": name, "source": source, "error": None})
    return results


class YouTubeSource(BaseModel):
    url: str = Field(min_length=1, max_length=500)


@router.post("/notebooks/{notebook_id}/sources/youtube", status_code=202)
async def add_youtube_source(notebook_id: str, body: YouTubeSource):
    """Add a YouTube video to a notebook. Its audio is transcribed in the background."""
    notebooks.require_notebook(notebook_id)
    try:
        source = await in_thread(sources.create_video_source, notebook_id, body.url)  # asks YouTube about the video
    except sources.SourceError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    spawn(in_thread(sources.ingest, source["slug"]))
    return source


@router.delete("/sources/{slug}", status_code=204)
def delete_source(slug: str):
    sources.delete_source(slug)


# --- chat ------------------------------------------------------------------------------------

class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=8000)
    source_slugs: list[str] = []
    mode: Literal["qa", "agent"] = "agent"  # qa searches and answers. agent can also grep the sources and draw diagrams.


def _engine(request: Request) -> chat.ChatEngine:
    return request.app.state.chat


@router.get("/notebooks/{notebook_id}/chat/sessions")
def list_sessions(notebook_id: str):
    notebooks.require_notebook(notebook_id)
    return chat.list_sessions(notebook_id)


@router.post("/notebooks/{notebook_id}/chat/sessions", status_code=201)
def create_session(notebook_id: str):
    notebooks.require_notebook(notebook_id)
    return chat.create_session(notebook_id)


@router.patch("/chat/sessions/{session_id}")
def rename_session(session_id: str, body: TitleRequest):
    session = chat.rename_session(session_id, body.title)
    if session is None:
        raise HTTPException(404, "No such chat.")
    return session


@router.delete("/chat/sessions/{session_id}", status_code=204)
async def delete_session(session_id: str, request: Request):
    if chat.get_session(session_id) is None:
        raise HTTPException(404, "No such chat.")
    await _engine(request).delete_thread(session_id)
    chat.delete_session_row(session_id)


@router.get("/chat/sessions/{session_id}/messages")
async def session_messages(session_id: str, request: Request):
    if chat.get_session(session_id) is None:
        raise HTTPException(404, "No such chat.")
    return await _engine(request).history(session_id)


@router.get("/chat/sessions/{session_id}/context")
async def session_context(session_id: str, request: Request):
    """How much of the model's context window this chat has filled: {used, window} in tokens."""
    if chat.get_session(session_id) is None:
        raise HTTPException(404, "No such chat.")
    return await _engine(request).context_usage(session_id)


@router.post("/chat/sessions/{session_id}/messages")
async def send_message(session_id: str, body: ChatRequest, request: Request):
    """Ask a question about the selected sources. Answers stream back as server-sent events."""
    session = chat.get_session(session_id)
    if session is None:
        raise HTTPException(404, "No such chat.")
    # A chat can only draw on the sources of its own notebook.
    ready = {s["slug"]: s for s in sources.list_sources(session["notebook_id"]) if s["status"] == "ready"}
    slugs = [s for s in body.source_slugs if s in ready]
    if not slugs:
        raise HTTPException(422, "Select at least one processed source to ask about.")
    unindexed = [s for s in slugs if not ready[s]["indexed"]]  # short transcripts: no search, the whole text is read

    chat.touch_session(session_id)
    engine = _engine(request)  # a fresh chat is named when the turn ends, from the question and the agent's answer

    async def events():
        async for event in engine.stream(session_id, body.message, [ready[s] for s in slugs], session["notebook_id"], unindexed, body.mode):
            yield f"data: {json.dumps(event)}\n\n"

    return StreamingResponse(
        events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


# --- figures ----------------------------------------------------------------------------------

class DeliverRequest(BaseModel):
    source_slugs: list[str] = []


@router.get("/chat/sessions/{session_id}/figures")
def session_figures(session_id: str):
    """The chat's figures and their progress. The chat panel polls this and starts the delivery of a finished one."""
    if chat.get_session(session_id) is None:
        raise HTTPException(404, "No such chat.")
    return [figures.public(f) for f in figures.list_figures(session_id)]


@router.get("/figures/{figure_id}/file")
def figure_file(figure_id: str):
    figure = figures.require_figure(figure_id)
    if figure["status"] != "done" or not figure["content"]:
        raise HTTPException(404, "This figure has no file.")
    try:
        data = data_store.read_bytes(figure["content"])
    except OSError:
        raise HTTPException(404, "This figure has no file.") from None
    if figure["kind"] == figures.KIND_DEMO:
        # A demo is generated code that must run. The policy gives it an origin of its own, so it cannot reach the app or
        # the network, in the chat's frame and when opened in a tab.
        media_type, policy = "text/html; charset=utf-8", DEMO_POLICY
    else:
        # An SVG opened on its own could run script, so this policy sandboxes it. In an <img> it never runs script.
        media_type, policy = "image/svg+xml", "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    return Response(data, media_type=media_type, headers={"Content-Security-Policy": policy, "X-Content-Type-Options": "nosniff"})


@router.post("/chat/sessions/{session_id}/figures/{figure_id}/deliver")
async def deliver_figure(session_id: str, figure_id: str, body: DeliverRequest, request: Request):
    """Send a finished figure to the chat agent, which tells the user about it. Streams that turn like a message turn.
    A second delivery of the same figure does nothing."""
    session = chat.get_session(session_id)
    figure = figures.get_figure(figure_id)
    if session is None or figure is None or figure["session_id"] != session_id:
        raise HTTPException(404, "No such figure in this chat.")
    ready = {s["slug"]: s for s in sources.list_sources(session["notebook_id"]) if s["status"] == "ready"}
    slugs = [s for s in body.source_slugs if s in ready]  # no selected source is fine, because the agent only describes the picture
    unindexed = [s for s in slugs if not ready[s]["indexed"]]
    engine = _engine(request)

    async def events():
        async for event in engine.stream_figure(session_id, figure_id, [ready[s] for s in slugs], session["notebook_id"], unindexed):
            yield f"data: {json.dumps(event)}\n\n"

    return StreamingResponse(
        events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


# --- saved answer preferences ------------------------------------------------------------------

@router.get("/notebooks/{notebook_id}/preferences")
def list_preferences(notebook_id: str):
    """What the chat assistant has remembered about how to answer in this notebook (its own and the global ones)."""
    notebooks.require_notebook(notebook_id)
    return preferences.list_visible(notebook_id)


@router.delete("/preferences/{preference_id}", status_code=204)
def delete_preference(preference_id: str):
    if not preferences.remove(preference_id):
        raise HTTPException(404, "No such preference.")


# --- generating episodes ----------------------------------------------------------------------

class GenerateRequest(BaseModel):
    source_slugs: list[str] = []  # several sources make one combined episode
    source_slug: str | None = None  # a single source (the original form)
    format: str | None = None  # an id from GET /formats; the default format when left out
    instructions: str | None = None  # custom instructions that steer the episode within its format
    format_description: str | None = None  # the user's own description of the episode (required for "custom")
    aspect_ratio: str | None = None # aspect ratio selected by the user

class DecisionRequest(BaseModel):
    approved: bool
    feedback: str = ""


@router.post("/generate", status_code=202)
async def generate(body: GenerateRequest):
    slugs = body.source_slugs or ([body.source_slug] if body.source_slug else [])
    job = generation.start_generation(slugs, body.format, body.instructions, body.format_description)
    spawn(in_thread(generation.advance, job["id"]))
    return generation.describe(job)


@router.get("/formats")
def list_formats():
    """The episode formats a run can be made in (no agent instructions: just what the UI shows)."""
    return formats.list_formats()


@router.get("/notebooks/{notebook_id}/jobs")
def list_jobs(notebook_id: str):
    notebooks.require_notebook(notebook_id)
    return [generation.describe(j) for j in generation.list_jobs(notebook_id)]


@router.get("/jobs/{job_id}")
def get_job(job_id: str):
    job = generation.get_job(job_id)
    if job is None:
        raise HTTPException(404, "No such job.")
    return generation.describe(job)


@router.delete("/jobs/{job_id}", status_code=204)
def delete_job(job_id: str):
    """Remove a failed run from the list. Refused (409) for a run that is still going or finished."""
    generation.delete_job(job_id)


@router.post("/jobs/{job_id}/decision", status_code=202)
async def decide(job_id: str, body: DecisionRequest):
    job = generation.submit_decision(job_id, body.approved, body.feedback)
    spawn(in_thread(generation.advance, job_id, {"approved": body.approved, "feedback": body.feedback}))
    return generation.describe(job)


def _stored_file(path_str: str) -> Path:
    """A local file for a stored path, pulling it from the bucket when the local view lacks it."""
    p = Path(path_str)
    if p.is_file():
        return p
    rel = data_store.relpath(p)
    if data_store.exists(rel):
        return data_store.ensure_local(rel)
    return p


@router.get("/jobs/{job_id}/audio")
def job_audio(job_id: str):
    """The audio the job is waiting for approval on."""
    gate = (generation.get_job(job_id) or {}).get("gate") or {}
    path = _stored_file(gate.get("audio_path") or "")
    if not path.is_file():
        raise HTTPException(404, "No audio to review for this job.")
    return FileResponse(path, media_type="audio/mpeg")


# --- episodes ----------------------------------------------------------------------

def _episode(row: dict) -> dict:
    return {
        "id": row["id"], "slug": row["slug"], "title": row["title"], "created_at": row["created_at"],
        "audio_url": f"/api/episodes/{row['id']}/audio",
    }


@router.get("/notebooks/{notebook_id}/episodes")
def list_episodes(notebook_id: str):
    notebooks.require_notebook(notebook_id)
    return [_episode(e) for e in generation.list_episodes(notebook_id)]


@router.delete("/episodes/{episode_id}", status_code=204)
def delete_episode(episode_id: str):
    generation.delete_episode(episode_id)


@router.get("/episodes/{episode_id}/audio")
def episode_audio(episode_id: str):
    episode = generation.get_episode(episode_id)
    if episode is None:
        raise HTTPException(404, "No audio for this episode.")
    path = _stored_file(episode["audio_path"])
    if not path.is_file():
        raise HTTPException(404, "No audio for this episode.")
    return FileResponse(path, media_type="audio/mpeg")


# --- reports ----------------------------------------------------------------------

def _report(row: dict) -> dict:
    """A report as the list shows it: everything but its content."""
    return {
        "id": row["id"], "title": row["title"], "format": row["format"], "status": row["status"],
        "error": row["error"], "source_slugs": row["source_slugs"], "created_at": row["created_at"],
    }


@router.get("/reports-formats")
def list_report_formats():
    """The report formats a report can be made in (no agent instructions: just what the UI shows)."""
    return reports.list_report_formats()


@router.get("/notebooks/{notebook_id}/reports")
def list_reports(notebook_id: str):
    notebooks.require_notebook(notebook_id)
    return [_report(r) for r in reports.list_reports(notebook_id)]


@router.post("/notebooks/{notebook_id}/reports", status_code=202)
async def create_report(notebook_id: str, body: GenerateRequest):
    """Start a report from the selected sources. It is written in the background: poll the list for its status."""
    slugs = body.source_slugs or ([body.source_slug] if body.source_slug else [])
    row, fmt, instructions, description = reports.start_report(notebook_id, slugs, body.format, body.instructions, body.format_description)
    spawn(reports.run_report(row["id"], fmt, instructions, description))
    return _report(row)


@router.get("/reports/{report_id}")
def get_report(report_id: str):
    """One report with its content (markdown)."""
    row = reports.require_report(report_id)
    return {**_report(row), "content": row["content"]}


@router.delete("/reports/{report_id}", status_code=204)
def delete_report(report_id: str):
    reports.delete_report(report_id)

# --- infographics ----------------------------------------------------------------

def _infographic(row: dict) -> dict:
    """An infographic as the list shows it. `image_url` is set once the image exists."""
    done = row["status"] == "done"
    return {
        "id": row["id"], "title": row["title"], "status": row["status"], "stage": row["stage"], "error": row["error"],
        "aspect_ratio": row["aspect_ratio"], "source_slugs": row["source_slugs"], "created_at": row["created_at"],
        "image_url": f"/api/infographics/{row['id']}/image" if done else None,
        "review": row["review"], "brief": row["brief"], "drawing_prompt": row["drawing_prompt"],
    }


@router.get("/notebooks/{notebook_id}/infographics")
def list_infographics(notebook_id: str):
    notebooks.require_notebook(notebook_id)
    return [_infographic(r) for r in infographic_creation.list_infographics(notebook_id)]


@router.post("/notebooks/{notebook_id}/infographics", status_code=202)
async def create_infographic(notebook_id: str, body: GenerateRequest):
    """Start an infographic from the selected sources. It is drawn in the background (minutes: the critic sends it back
    for another pass until it is good): poll the list for its status and stage. `instructions` only steers the design."""
    slugs = body.source_slugs or ([body.source_slug] if body.source_slug else [])
    row = infographic_creation.start_infographic_generation(notebook_id, slugs, body.aspect_ratio, body.instructions)
    spawn(in_thread(infographic_creation.generate_infographic, row["id"]))
    return _infographic(row)


@router.get("/infographics/{infographic_id}")
def get_infographic(infographic_id: str):
    return _infographic(infographic_creation.require_infographic(infographic_id))


@router.get("/infographics/{infographic_id}/image")
def infographic_image(infographic_id: str):
    infographic = infographic_creation.require_infographic(infographic_id)
    path = _stored_file(infographic["img_path"]) if infographic["img_path"] else None
    if path is None or not path.is_file():
        raise HTTPException(404, "No image for this infographic.")
    return FileResponse(path, media_type="image/png")


@router.delete("/infographics/{infographic_id}", status_code=204)
def delete_infographic(infographic_id: str):
    infographic_creation.delete_infographic(infographic_id)
