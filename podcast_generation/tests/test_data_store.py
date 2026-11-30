"""Tests for the data-store abstraction (podcast_generation.data_store).

They run against an in-memory fsspec filesystem (memory://) by pointing the
DATA_STORE env var at it, so no Hugging Face bucket or network is needed.
The default (no DATA_STORE) is the local data folder and is covered by the
rest of the suite, which keeps using settings.DATA_DIR directly.
"""

import pytest

from podcast_generation import data_store


@pytest.fixture()
def memory_store(monkeypatch, tmp_path):
    """DATA_STORE=memory://... plus a temp local-cache dir for the local view."""
    monkeypatch.setenv("DATA_STORE", "memory://test/data")
    monkeypatch.setattr(data_store, "TMP_DIR", tmp_path)
    data_store._fs_cache.clear()
    yield
    data_store._fs_cache.clear()


def test_is_remote_and_root(memory_store):
    assert data_store.is_remote()
    assert data_store.root() == "memory://test/data"
    assert data_store.path("a/b.md") == "memory://test/data/a/b.md"


def test_write_read_roundtrip(memory_store):
    data_store.write_text("slug/book.md", "hello")
    assert data_store.read_text("slug/book.md") == "hello"
    assert data_store.is_file("slug/book.md")
    assert data_store.exists("slug")
    assert data_store.read_bytes("slug/book.md") == b"hello"


def test_append_and_glob(memory_store):
    data_store.write_text("slug/a_book_content.md", "one\n")
    data_store.append_text("slug/a_book_content.md", "two\n")
    assert data_store.read_text("slug/a_book_content.md") == "one\ntwo\n"
    data_store.write_text("slug/b_book_content.md", "x")
    found = data_store.glob("slug/*book_content.md")
    assert [data_store.relpath(f) for f in found] == ["slug/a_book_content.md", "slug/b_book_content.md"]


def test_copy_move_remove(memory_store):
    data_store.write_text("slug/script.md", "v1")
    data_store.copy("slug/script.md", "slug/archive/old/script.md")
    assert data_store.read_text("slug/archive/old/script.md") == "v1"
    data_store.move("slug/script.md", "slug/archive/old/script.md")  # copy over, then remove source
    assert not data_store.exists("slug/script.md")
    assert data_store.read_text("slug/archive/old/script.md") == "v1"
    data_store.remove("slug/archive/old/script.md")
    assert not data_store.exists("slug/archive/old/script.md")


def test_relpath_accepts_store_local_and_cache_paths(memory_store):
    data_store.write_text("slug/x.md", "x")
    assert data_store.relpath("memory://test/data/slug/x.md") == "slug/x.md"
    assert data_store.relpath(str(data_store.local_path("slug/x.md"))) == "slug/x.md"
    assert data_store.relpath("slug/x.md") == "slug/x.md"


def test_local_view_mirrors_writes(memory_store):
    data_store.write_text("slug/x.md", "x")
    lp = data_store.local_path("slug/x.md")
    assert lp.is_file() and lp.read_text(encoding="utf-8") == "x"
    assert data_store.local_root() != data_store.root()


def test_ensure_local_downloads_from_store(memory_store):
    data_store.write_text("slug/y.md", "y")
    lp = data_store.local_path("slug/y.md")
    lp.unlink()  # simulate a wiped cache
    out = data_store.ensure_local("slug/y.md")
    assert out.is_file() and out.read_text(encoding="utf-8") == "y"


def test_local_mode_defaults(monkeypatch, tmp_path):
    monkeypatch.delenv("DATA_STORE", raising=False)
    monkeypatch.setattr(data_store, "TMP_DIR", tmp_path)
    data_store._fs_cache.clear()
    assert not data_store.is_remote()
    assert data_store.local_root() == data_store.Path(data_store.DATA_DIR)
    data_store._fs_cache.clear()


def test_project_path_routes_data_to_local_view(memory_store):
    from podcast_generation.settings import project_path

    p = project_path("data/slug/script.md")
    assert p == data_store.local_path("slug/script.md")
    assert project_path("uploads/x.pdf").is_absolute()  # non-data paths unchanged


def test_service_layer_uses_the_store(memory_store):
    from podcast_generation.services import formats

    fmt = formats.Format(id="custom", label="Custom", description="d", body="", plan_criteria="", default=False, order=1)
    formats.write_brief("slug1", fmt, "do it well")
    assert "do it well" in formats.read_brief("slug1")
    assert data_store.is_file("slug1/episode_brief.md")  # landed in the store, not just the cache
