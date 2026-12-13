"""Chroma vector store for ingested books, plus the batched loader.

The collections are named after the index version (index_version.py), so a new embedding model or chunker
starts empty instead of mixing its vectors with the old ones; collections of an older version stay on disk, unused.
"""
import logging
from typing import List

from podcast_generation.settings import CHROMA_DIR

log = logging.getLogger(__name__)

from langchain_chroma import Chroma
from langchain_core.documents import Document
from tqdm import tqdm

from podcast_generation.agents.content_specialists.utils import get_book_path

from .embeddings import OpenRouterEmbedding
from .index_version import collection_name

embeddings = OpenRouterEmbedding()
vector_store = Chroma(
    collection_name=collection_name("books_for_podcast"),
    embedding_function=embeddings,
    persist_directory=str(CHROMA_DIR),
)

summaries_vector_store = Chroma(
    collection_name=collection_name("books_for_podcast_level_summaries"),
    embedding_function=embeddings,
    persist_directory=str(CHROMA_DIR),
)


def populate_vector_db(
    chunks: List[Document],
    vector_store: Chroma = vector_store,
    batch_size: int = 64,
    pause_seconds: float = 10,
) -> None:
    # Re-ingesting a book replaces its old chunks instead of duplicating them.
    for slug in sorted({c.metadata["book_slug"] for c in chunks}):
        vector_store.delete(where={"book_slug": slug})
    for idx in tqdm(range(0, len(chunks), batch_size)):
        try:
            batch = chunks[idx: idx + batch_size]
            vector_store.add_documents(batch)
            # if idx + batch_size < len(chunks):
            #     time.sleep(pause_seconds)
        except Exception as error:
            log.warning("Vector store batch at %d (%d chunks) failed and was skipped: %s", idx, len(batch), error)
            continue


def delete_book_vectors(slug: str) -> None:
    """Remove everything indexed for a book: its chunks and the summaries of the text around them."""
    for store in (vector_store, summaries_vector_store):
        store.delete(where={"book_slug": slug})


def backfill_book_slugs(vector_store: Chroma = vector_store) -> int:
    """Add `book_slug` to chunks ingested before that field existed. Returns how many were updated."""
    got = vector_store.get(include=["metadatas"])
    ids, metadatas = [], []
    for id_, meta in zip(got["ids"], got["metadatas"], strict=False):
        if "book_slug" not in meta and meta.get("Title"):
            ids.append(id_)
            metadatas.append({**meta, "book_slug": get_book_path(meta["Title"])})
    for i in range(0, len(ids), 500):
        vector_store._collection.update(ids=ids[i:i + 500], metadatas=metadatas[i:i + 500])
    return len(ids)
