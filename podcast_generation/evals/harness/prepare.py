"""Freeze a source as a fixture under `evals/fixtures/<name>/`:

    # a source the app already has (read from your data store, never written to)
    uv run python -m evals.harness.prepare --name genai_masterplan --title "The Generative AI Career Masterplan"
    # a new PDF, parsed and indexed for the fixture only
    uv run python -m evals.harness.prepare --name my_paper --title "My Paper" --pdf path/to/paper.pdf

What exists is copied. What is missing (the parsed text of a PDF, its search chunks, the digest, the expert persona)
is built in a workspace with real model calls. A failed run continues where it stopped when you run it again.
"""
import argparse
import json
import re
import shutil
import sys
from pathlib import Path

from evals.harness import workspace

# What a fixture keeps of data/<slug>/. Plans and scripts are outputs under test, so they are never copied.
_SOURCE_FILES = ("book_content.md", "book_content.metadata.json", "source.json")
_DERIVED_FILES = ("book_digest.md", "book_digest.json", "expert_persona.md")
_COLLECTIONS = ("books_for_podcast", "books_for_podcast_level_summaries")  # as in book_preprocessing/store.py
INDEX_DIR = "podcast_books_db"


def slug_of(title: str) -> str:
    """As `get_book_path`, without importing the package."""
    return re.sub(r"[:,\s]+", "_", title.strip()).lower()


def _video_meta(title: str, text: str) -> dict | None:
    """`source.json` for a transcript stored without one: otherwise the pipeline takes it to be search-indexed."""
    from podcast_generation.book_preprocessing.source_meta import (
        FULL_TEXT_MAX_WORDS,
        count_words,
    )
    from podcast_generation.book_preprocessing.video import is_transcript

    if not is_transcript(text):
        return None
    words = count_words(text)
    url = re.search(r"https://\S+", text)
    return {"kind": "youtube", "title": title, "url": url.group(0) if url else "", "words": words,
            "indexed": words > FULL_TEXT_MAX_WORDS}


def _copy_from_store(title: str, folder: Path, rebuild_persona: bool) -> None:
    from podcast_generation import data_store

    slug = slug_of(title)
    if not data_store.exists(f"{slug}/book_content.md"):
        sys.exit(f"No source '{slug}' in {data_store.store_uri()}. For a new PDF, pass --pdf.")
    for filename in _SOURCE_FILES + _DERIVED_FILES:
        if filename == "expert_persona.md" and rebuild_persona:
            continue
        if data_store.exists(f"{slug}/{filename}"):
            data_store.get(f"{slug}/{filename}", folder / filename)
    meta_path = folder / "source.json"
    if not meta_path.is_file() and (meta := _video_meta(title, (folder / "book_content.md").read_text(encoding="utf-8"))):
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")


def _is_indexed(folder: Path) -> bool:
    meta = folder / "source.json"
    return not meta.is_file() or bool(json.loads(meta.read_text(encoding="utf-8")).get("indexed", True))


def copy_chunks(slug: str, source_dir: Path, target_dir: Path) -> int:
    """Copy one source's chunks, embeddings included, into a small index of its own. Returns the number of passages."""
    import chromadb
    from langchain_chroma import Chroma

    from podcast_generation.book_preprocessing.index_version import collection_name

    source = chromadb.PersistentClient(path=str(source_dir))
    passages = 0
    for base in _COLLECTIONS:
        name = collection_name(base)
        got = source.get_collection(name).get(where={"book_slug": slug}, include=["embeddings", "documents", "metadatas"])
        target = Chroma(collection_name=name, persist_directory=str(target_dir))
        if got["ids"]:
            target._collection.add(ids=got["ids"], embeddings=got["embeddings"], documents=got["documents"],
                                   metadatas=got["metadatas"])
        if base == _COLLECTIONS[0]:
            passages = len(got["ids"])
    return passages


def _gather_inputs(args: argparse.Namespace, home: Path) -> None:
    """Put everything that already exists into a new workspace."""
    from podcast_generation import data_store

    slug = slug_of(args.title)
    folder = home / "data" / slug
    folder.mkdir(parents=True)
    data_store.get("host_persona.md", home / "data" / "host_persona.md")
    if args.pdf:
        return  # the worker parses it
    _copy_from_store(args.title, folder, args.rebuild_persona)
    if _is_indexed(folder) and not copy_chunks(slug, workspace.REPO / INDEX_DIR, home / INDEX_DIR):
        shutil.rmtree(home)
        sys.exit(f"'{slug}' has no chunks in {INDEX_DIR}/. Reindex it in the app first.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--name", required=True, help="the fixture's folder name under evals/fixtures/")
    parser.add_argument("--title", required=True, help="the source's title; its slug is the source's folder name")
    parser.add_argument("--pdf", type=Path, help="parse this PDF instead of copying a source from the data store")
    parser.add_argument("--rebuild-persona", action="store_true", help="do not copy the source's existing persona "
                        "(use it when the text was parsed again after the persona was written)")
    parser.add_argument("--timeout", type=float, default=3600)
    args = parser.parse_args()

    slug = slug_of(args.title)
    target = workspace.FIXTURES / args.name
    if target.exists():
        sys.exit(f"{target} exists. Delete it to rebuild; experiments before and after are then not comparable.")
    if args.pdf and not args.pdf.is_file():
        sys.exit(f"No PDF at {args.pdf}")

    home = workspace.RUNS / "prepare" / args.name
    if home.exists():
        print(f"Continuing in {home}")
    else:
        _gather_inputs(args, home)

    job = {"stage": "prepare", "book_title": args.title, "thread_id": f"eval::prepare::{args.name}",
           "pdf": str(args.pdf.resolve()) if args.pdf else ""}
    result = workspace.run_worker(home, job, args.timeout)
    if result.get("error"):
        sys.exit(f"Preparing failed:\n{result['error']}\nRun the same command to continue. Log: {home / 'worker.log'}")

    inputs = home / "data"
    (target / "data" / slug).mkdir(parents=True)
    shutil.copy2(inputs / "host_persona.md", target / "data" / "host_persona.md")
    for filename in _SOURCE_FILES + _DERIVED_FILES:
        if (inputs / slug / filename).is_file():
            shutil.copy2(inputs / slug / filename, target / "data" / slug / filename)
    if _is_indexed(inputs / slug):
        shutil.copytree(home / INDEX_DIR, target / INDEX_DIR)
    shutil.rmtree(home / INDEX_DIR, ignore_errors=True)  # kept in the fixture; the workspace is only for the log

    print(f"Fixture written to {target}")
    print(f"Built: {result['built']}  Cost: ${result['cost_usd']:.4f}  Time: {result['seconds'] / 60:.1f} min")
    for warning in result["warnings"]:
        print(f"Warning: {warning[:300]}")


if __name__ == "__main__":
    main()
