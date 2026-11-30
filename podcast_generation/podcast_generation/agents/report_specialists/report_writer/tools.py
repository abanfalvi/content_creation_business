from dataclasses import dataclass

from langchain.tools import tool, ToolRuntime

from podcast_generation import data_store
from podcast_generation.book_preprocessing.source_meta import is_indexed, read_book, read_meta


@dataclass
class ReportAgentContext:
    book_titles: list[str]  # the slugs of the sources the report is made from (the name is kept for the digest tool)


def _digest_of(slug: str) -> str:
    """What the writer reads for one source: its digest, or the whole text of a short transcript (it has no digest)."""
    if not is_indexed(slug):
        # A short transcript has no digest: it is small enough to read whole, line numbers included.
        lines = read_book(slug).splitlines(keepends=True)
        return (
            "This source is short (the transcript of a video), so there is no digest: below is the whole text, "
            "with line numbers. The speaker is the author. Verify exact names, numbers and quotes against it "
            "before you write them into the report; a transcript can mishear them. Use your read_full_source tool to read the transcript.\n\n"
        )
    try:
        return data_store.read_text(f"{slug}/book_digest.md")
    except OSError:
        return (
            "No digest could be read for this source. Get to know it with semantic_search_sources and "
            "keyword_search_sources instead, and keep the searches targeted."
        )


class ReportWriterTools:

    @tool
    @staticmethod
    def read_book_digest(runtime: ToolRuntime[ReportAgentContext]) -> str:
        "Read the digest of every selected source: a compact map of the whole source built in advance, with its thesis, structure, central frameworks, the author's voice (verbatim quotes) and how it handles objections, then for every stretch of the source a summary with claims, frameworks, examples and objections. Read it first, before any other reading. The line numbers and [L..] marks in it are for your orientation only: never write them into the report. It takes no arguments."
        parts = []
        for slug in runtime.context.book_titles:
            title = read_meta(slug).get("title") or slug
            parts.append(f"=== SOURCE: {title} ===\n\n{_digest_of(slug)}")  # one source with no digest does not hide the others
        return "\n\n".join(parts)
