import os
from pathlib import Path

from dotenv import load_dotenv
from pydantic import Field, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

PACKAGE_DIR = Path(__file__).resolve().parent

# The project root holds .env, data/, checkpoints/ and the other runtime state.
# It is the folder above this package in a source checkout; set PODCAST_HOME to
# point somewhere else (e.g. when the package is installed rather than checked out).
PROJECT_ROOT = Path(os.environ.get("PODCAST_HOME") or PACKAGE_DIR.parent).resolve()

load_dotenv(PROJECT_ROOT / ".env")

# Opik reads its workspace/key from OPIK_* variables; the project name is fixed here.
os.environ.setdefault("OPIK_PROJECT_NAME", "podcast_generation")

# --- Runtime state (gitignored) --------------------------------------------------
DATA_DIR = PROJECT_ROOT / "data"                    # per-book working files: data/<slug>/...
CHECKPOINT_DIR = PROJECT_ROOT / "checkpoints"       # LangGraph SQLite checkpoints, one DB per tier
CHROMA_DIR = PROJECT_ROOT / "podcast_books_db"      # vector store of ingested books
TMP_DIR = PROJECT_ROOT / "tmp"                      # scratch space (per-turn TTS clips)
MCP_TOKEN_PATH = PROJECT_ROOT / ".mcp_tokens.json"  # cached OAuth tokens for the MCP servers
UPLOAD_DIR = PROJECT_ROOT / "uploads"               # source PDFs as uploaded in the web app
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "100")) * 1024 * 1024  # per uploaded source PDF
APP_DB_PATH = PROJECT_ROOT / "app.db"              # web app records: sources, chat sessions, jobs, episodes
QUEUE_DB_PATH = PROJECT_ROOT / "queue.db"          # background jobs waiting for the worker (Huey)
FRONTEND_DIST = PROJECT_ROOT / "frontend" / "dist"  # built React app, served by the API when present

# E2B sandbox template the audio engineer agent edits in (Remotion pre-installed).
# Build it once with `uv run python -m podcast_generation.sandbox_template`.
E2B_TEMPLATE = os.environ.get("E2B_TEMPLATE", "podcast-remotion")
# For interactive demos in the chat. Build it once with `uv run python -m podcast_generation.sandbox_template demo`.
E2B_DEMO_TEMPLATE = os.environ.get("E2B_DEMO_TEMPLATE", "podcast-demo")

# --- Files that live inside the package --------------------------------------------
SKILLS_DIR = PACKAGE_DIR / "skills"                 # skill files, one folder per tier


def project_path(path: str | os.PathLike) -> Path:
    """Resolve a path that came from outside the code (the model, saved state, a CLI flag).

    Relative paths are taken relative to the project root, which is how the prompts
    describe them (`data/<slug>/...`); absolute paths are returned unchanged.
    `data/...` paths follow the data store (a local cache folder when DATA_STORE
    points at a Hugging Face bucket), so path-based consumers keep working.
    """
    p = Path(path)
    if p.is_absolute():
        return p
    if p.parts and p.parts[0] == "data":
        from podcast_generation import data_store

        return data_store.local_path("/".join(p.parts[1:]))
    return PROJECT_ROOT / p


def checkpoint_db(tier: str) -> Path:
    """Path of a tier's checkpoint database (`content`, `production`).
    Creates the checkpoints folder if it is missing."""
    CHECKPOINT_DIR.mkdir(parents=True, exist_ok=True)
    return CHECKPOINT_DIR / f"{tier}_checkpoints.db"


def require_env(name: str) -> str:
    """Return a required environment variable, or fail with a message that says where to set it."""
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"{name} is not set. Add it to {PROJECT_ROOT / '.env'} or the environment.")
    return value


class Settings(BaseSettings):
    """Typed configuration, read from the environment and `PROJECT_ROOT/.env` (see `.env.example`).

    Only keys the app cannot run without are required; the optional integrations stay
    optional so a feature can be left unconfigured (the web app logs what is missing).
    """

    model_config = SettingsConfigDict(env_file=PROJECT_ROOT / ".env", extra="ignore")

    openrouter_api_key: str = Field(min_length=1)  # every LLM, embedding, rerank, TTS and image call
    datalab_api_key: str | None = None                # PDF parsing during ingestion (MinerU runs on Datalab)
    e2b_api_key: str | None = None                  # sandboxes: diagrams, demos, the audio engineer
    opik_api_key: str | None = None                 # tracing (optional)
    opik_workspace: str | None = None
    data_store: str | None = None                   # hf://buckets/<namespace>/<bucket>[/<prefix>]
    chat_context_window: int | None = None          # overrides the chat model's context window
    podcast_host: str = "127.0.0.1"
    podcast_port: int = 8000
    chroma_host: str = "localhost"                  # the Chroma server; empty opens CHROMA_DIR directly (one process only)
    chroma_port: int = 8001                         # not Chroma's default 8000, which is the API's port


def load_settings() -> Settings:
    """Build the Settings, failing at boot with every missing key named, instead of
    halfway through a job when a key is first used."""
    try:
        return Settings()  # type: ignore[call-arg]  # pydantic-settings builds the model from the environment
    except ValidationError as exc:
        missing = ", ".join(str(err["loc"][0]).upper() for err in exc.errors() if err["loc"])
        raise RuntimeError(
            f"Missing required settings: {missing}. Add them to {PROJECT_ROOT / '.env'} or the "
            f"environment (see .env.example)."
        ) from exc


def warn_missing_optional(settings: Settings, log) -> None:
    """Log which optional integrations are not configured, so a feature failing later is no surprise."""
    missing = []
    if not settings.datalab_api_key:
        missing.append("PDF ingestion (set DATALAB_API_KEY)")
    if not settings.e2b_api_key:
        missing.append("E2B sandboxes: diagrams, demos, the audio engineer (set E2B_API_KEY)")
    if not settings.opik_api_key:
        missing.append("Opik tracing (set OPIK_API_KEY)")
    for feature in missing:
        log.warning("%s is not configured", feature)
