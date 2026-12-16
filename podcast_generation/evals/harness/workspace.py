"""Throwaway project folders for eval runs, and the subprocess that works inside one.

A workspace is a `PODCAST_HOME`: data, checkpoints and the vector store of a run all live in it. The package reads
`PODCAST_HOME` once at import, so every run needs its own process (see worker.py).

This module must not import `podcast_generation`.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from dotenv import dotenv_values

REPO = Path(__file__).resolve().parents[2]
EVALS = REPO / "evals"
FIXTURES = EVALS / "fixtures"  # frozen inputs (gitignored: they hold source text)
PROBLEMS = EVALS / "problems"  # the cases
RUNS = EVALS / "runs"          # one workspace per run, kept so the outputs can be read (gitignored)

EVAL_PROJECT = "podcast_generation_evals"  # the Opik project of eval traces, datasets and experiments


def worker_env(home: Path) -> dict[str, str]:
    """The environment of a worker: the real `.env`, redirected into the workspace."""
    env = {k: v for k, v in dotenv_values(REPO / ".env").items() if v is not None}
    env.update(os.environ)
    env["PODCAST_HOME"] = str(home)
    env["DATA_STORE"] = ""  # empty rather than removed, so that no .env can fill it back in
    env["CHROMA_HOST"] = ""  # the workspace's own search index, not the app's Chroma server
    env["OPIK_PROJECT_NAME"] = EVAL_PROJECT
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"  # so worker.log shows progress while the run is going
    return env


def create(home: Path, fixture: Path) -> None:
    """Make a new workspace from a copy of the fixture: its data folder and, for an indexed source, its search
    index. Fails if the workspace already exists."""
    shutil.copytree(fixture, home)


EXTRA = "extra"  # a fixture's inputs for single suites (a frozen plan). Each case that uses one hashes it itself.


def fingerprint(folder: Path) -> str:
    """A short hash of the files every suite reads, so that a changed fixture shows up as a changed dataset item."""
    digest = hashlib.sha256()
    for path in sorted(p for p in folder.rglob("*") if p.is_file() and p.relative_to(folder).parts[0] != EXTRA):
        digest.update(path.relative_to(folder).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def run_worker(home: Path, job: dict, timeout: float) -> dict:
    """Run one job in the workspace and return its result. A failure comes back as `{"error": ...}`, never raises:
    an exception from a task would abort the whole Opik experiment."""
    (home / "job.json").write_text(json.dumps(job, indent=2), encoding="utf-8")
    log_path = home / "worker.log"
    (home / "result.json").unlink(missing_ok=True)  # a resumed workspace must not hand back its last result
    with log_path.open("w", encoding="utf-8") as log:
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "evals.harness.worker", str(home)],
                cwd=REPO, env=worker_env(home), stdout=log, stderr=subprocess.STDOUT, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            return {"error": f"timed out after {timeout:.0f}s, see {log_path}"}
    result_path = home / "result.json"
    if not result_path.is_file():
        return {"error": f"worker exited with code {proc.returncode}, see {log_path}"}
    return json.loads(result_path.read_text(encoding="utf-8"))
