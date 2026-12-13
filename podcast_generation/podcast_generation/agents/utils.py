import re


def get_book_path(book_title: str):
    """Canonical book identity: the slug used for data/<slug>/ folders AND stored as
    `book_slug` metadata on every vector-DB chunk.

    Specialist state holds the human-readable title ("Contagious: Why Things Catch On");
    derive the slug with this function wherever one is needed. It is idempotent
    (a slug maps to itself), so a title and its slug are interchangeable inputs."""
    return re.sub(r"[:,\s]+", "_", book_title.strip()).lower()
