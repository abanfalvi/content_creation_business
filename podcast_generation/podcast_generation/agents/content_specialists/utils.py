import re
import sqlite3

from langgraph.checkpoint.sqlite import SqliteSaver

from podcast_generation.settings import checkpoint_db

conn = sqlite3.connect(checkpoint_db("content"), check_same_thread=False)
checkpointer = SqliteSaver(conn)

_TURN_START = re.compile(r"^\*\*([^*\n]+?):\*\*[ \t]*", re.M)  # `**Speaker:**` at the start of a line


def split_turns(script: str) -> list[tuple[str, str]]:
    """A script's (speaker, line) pairs. A turn starts at a `**Speaker:**` marker at the start of a line and runs to
    the next one, so emphasis inside a line cannot cut it short."""
    marks = list(_TURN_START.finditer(script))
    return [(mark.group(1).strip(), script[mark.end():following.start() if following else len(script)].strip())
            for mark, following in zip(marks, marks[1:] + [None], strict=False)]


def get_book_path(book_title: str):
    """Canonical book identity: the slug used for data/<slug>/ folders AND stored as
    `book_slug` metadata on every vector-DB chunk.

    Specialist state holds the human-readable title ("Contagious: Why Things Catch On");
    derive the slug with this function wherever one is needed. It is idempotent
    (a slug maps to itself), so a title and its slug are interchangeable inputs."""
    return re.sub(r"[:,\s]+", "_", book_title.strip()).lower()
