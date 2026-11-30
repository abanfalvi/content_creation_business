import json
from pathlib import Path

from podcast_generation import data_store

BOOK_FILENAME = "book_content.md"
META_FILENAME = "source.json"
FULL_TEXT_MAX_WORDS = 50_000  # at most this many words: no chunking, the model reads the whole file


def book_rel(slug: str) -> str:
    """Store-relative path of the source's text file."""
    return f"{slug}/{BOOK_FILENAME}"


def meta_rel(slug: str) -> str:
    """Store-relative path of the source's metadata file."""
    return f"{slug}/{META_FILENAME}"


def book_file(slug: str) -> Path:
    """Local path of the source's text file (the store's local view; see data_store)."""
    return data_store.local_path(book_rel(slug))


def meta_file(slug: str) -> Path:
    return data_store.local_path(meta_rel(slug))


def read_book(slug: str) -> str:
    """The source's full text, read from the data store."""
    return data_store.read_text(book_rel(slug))


def read_meta(slug: str) -> dict:
    try:
        return json.loads(data_store.read_text(meta_rel(slug)))
    except (OSError, ValueError):
        return {}


def write_meta(slug: str, **fields) -> dict:
    """Replace the source's facts (not merge: the previous source with this slug must leave nothing behind)."""
    data_store.write_text(meta_rel(slug), json.dumps(fields, indent=2))
    return fields


def update_meta(slug: str, **fields) -> dict:
    """Add facts to the source's existing ones (unlike write_meta, which starts over)."""
    return write_meta(slug, **{**read_meta(slug), **fields})


def delete_meta(slug: str) -> None:
    data_store.remove(meta_rel(slug))


def is_indexed(slug: str) -> bool:
    """Whether the source has chunks in the vector store (and so a digest and search)."""
    return bool(read_meta(slug).get("indexed", True))


def index_is_stale(slug: str) -> bool:
    """Whether the source's chunks were not built by the current embedding model and chunker.

    Only an indexed source can be stale, and it needs its text file to be rebuilt. A source indexed before
    versions were recorded has no `index_version`, so it counts as stale.
    """
    from .index_version import INDEX_VERSION

    if not (is_indexed(slug) and data_store.is_file(book_rel(slug))):
        return False
    meta = read_meta(slug)
    # A video indexed before its chunks carried time stamps cannot be cited at a moment: rebuild it.
    untimed_video = meta.get("kind") == "youtube" and not meta.get("timed_chunks")
    return meta.get("index_version") != INDEX_VERSION or untimed_video


def count_words(text: str) -> int:
    return len(text.split())


NOT_INDEXED_NOTE = (
    "This source is short, so it has no search index: it is read whole instead. "
    "Read data/{slug}/book_content.md with read_book_content, or search that file with grep_search."
)
