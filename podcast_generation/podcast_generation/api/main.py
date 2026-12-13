import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from podcast_generation.services import (
    chat,
    db,
    figures,
    generation,
    infographic_creation,
    notebooks,
    reindex,
    reports,
    sources,
)
from podcast_generation.settings import FRONTEND_DIST, load_settings, warn_missing_optional

from .routes import router

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = load_settings()  # required keys are checked here, at boot, not halfway through a job
    warn_missing_optional(cfg, log)
    db.init()
    sources.recover_interrupted()
    generation.recover_interrupted()
    reports.recover_interrupted()
    infographic_creation.recover_interrupted()
    figures.recover_interrupted()
    reindex.warn_if_stale()
    app.state.chat = chat.ChatEngine()  # connects to its checkpoint database on first use
    try:
        yield
    finally:
        await app.state.chat.aclose()


app = FastAPI(title="Level Up Lab", lifespan=lifespan)
app.include_router(router)


@app.exception_handler(notebooks.NotebookError)
@app.exception_handler(sources.SourceError)
@app.exception_handler(generation.GenerationError)
@app.exception_handler(reports.ReportError)
@app.exception_handler(infographic_creation.InfographicError)
@app.exception_handler(figures.FigureError)
async def _domain_error(_: Request, exc: Exception):
    return JSONResponse({"detail": str(exc)}, status_code=getattr(exc, "status_code", 400))


if FRONTEND_DIST.is_dir():
    app.mount("/", StaticFiles(directory=FRONTEND_DIST, html=True), name="web")


def run() -> None:
    """Entry point for `uv run podcast-server`."""
    import uvicorn

    cfg = load_settings()  # fail before the server binds if a required key is missing
    uvicorn.run(app, host=cfg.podcast_host, port=cfg.podcast_port)
