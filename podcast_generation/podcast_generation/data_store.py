"""Access layer for the per-book working files (the `data/<slug>/...` tree).

By default they live in the local folder `settings.DATA_DIR`. Set the `DATA_STORE`
environment variable to an ``hf://buckets/<namespace>/<bucket>[/<prefix>]`` URI to
keep them in a Hugging Face bucket instead: every read/write below then goes through
`HfFileSystem` (fsspec), so the rest of the code does not need to know which one is
active. Example in `.env`::

    DATA_STORE=hf://buckets/my-user/podcast-data

Some consumers cannot go through fsspec and need a real local path: langchain's
`FilesystemFileSearchMiddleware`, deepagents' `FilesystemBackend`, FastAPI's
`FileResponse`, pydub exports and the e2b sandbox. They use `local_path()` /
`local_root()` instead: with a local store that is the data folder itself; with a
bucket it is a local cache folder that `sync_down()` / `sync_up()` keep in sync with
the bucket at the orchestration boundaries (`services.sources.ingest`,
`services.generation.advance`). Writes made through this module are mirrored to the
cache immediately, so the cache stays coherent during a run.
"""

from __future__ import annotations

import os
from pathlib import Path

import fsspec

from podcast_generation.settings import DATA_DIR, TMP_DIR

CACHE_DIRNAME = "data_cache"


def store_uri() -> str:
    """The configured store URI: the `DATA_STORE` env var, or the local data folder."""
    return os.environ.get("DATA_STORE") or str(DATA_DIR)


def _protocol(uri: str) -> str | None:
    return uri.split("://", 1)[0] if "://" in uri else None


def is_remote() -> bool:
    proto = _protocol(store_uri())
    return proto is not None and proto != "file"


_fs_cache: dict[str, "fsspec.AbstractFileSystem"] = {}


def fs() -> "fsspec.AbstractFileSystem":
    """The fsspec filesystem for the configured store (`HfFileSystem` for hf:// URIs)."""
    uri = store_uri()
    if uri not in _fs_cache:
        proto = _protocol(uri)
        if proto == "hf":
            from huggingface_hub import HfFileSystem

            _fs_cache[uri] = HfFileSystem()
        elif proto is None:
            _fs_cache[uri] = fsspec.filesystem("file")
        else:
            _fs_cache[uri] = fsspec.filesystem(proto)
    return _fs_cache[uri]


def root() -> str:
    """The store root as a filesystem path (`hf://buckets/...` or an absolute local path)."""
    uri = store_uri()
    if _protocol(uri) is None:
        return str(Path(uri).resolve())
    return uri.rstrip("/")


def _norm(rel: str | os.PathLike) -> str:
    return str(rel).replace("\\", "/").strip("/")


def path(rel: str | os.PathLike = "") -> str:
    """The full filesystem path of a store-relative path."""
    rel = _norm(rel)
    return f"{root()}/{rel}" if rel else root()


def _ensure_parent(p: str) -> None:
    if _protocol(store_uri()) is None:
        Path(p).parent.mkdir(parents=True, exist_ok=True)
    else:
        parent = p.rsplit("/", 1)[0]
        if parent:
            try:
                fs().makedirs(parent, exist_ok=True)
            except (NotImplementedError, OSError):
                pass  # buckets have no real directories; the write creates the path


# --- reading / writing (store-direct, mirrored to the local cache when remote) --------


def read_bytes(rel: str | os.PathLike) -> bytes:
    with fs().open(path(rel), "rb") as f:
        return f.read()


def read_text(rel: str | os.PathLike) -> str:
    # Universal newlines, like Path.read_text: files written on Windows carry \r\n.
    return read_bytes(rel).decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def write_bytes(rel: str | os.PathLike, data: bytes) -> None:
    p = path(rel)
    _ensure_parent(p)
    with fs().open(p, "wb") as f:
        f.write(data)
    _mirror(rel, data, append=False)


def write_text(rel: str | os.PathLike, text: str) -> None:
    # Newline translation like Path.write_text on the local platform.
    write_bytes(rel, text.replace("\n", os.linesep).encode("utf-8"))


def append_bytes(rel: str | os.PathLike, data: bytes) -> None:
    p = path(rel)
    _ensure_parent(p)
    with fs().open(p, "ab") as f:
        f.write(data)
    _mirror(rel, data, append=True)


def append_text(rel: str | os.PathLike, text: str) -> None:
    append_bytes(rel, text.encode("utf-8"))


def exists(rel: str | os.PathLike) -> bool:
    return fs().exists(path(rel))


def is_file(rel: str | os.PathLike) -> bool:
    return fs().isfile(path(rel))


def is_dir(rel: str | os.PathLike) -> bool:
    return fs().isdir(path(rel))


def _with_root(p: str) -> str:
    """Re-attach the protocol/root to paths an fsspec glob/ls returned without it."""
    r = root()
    if p.startswith(r):
        return p
    bare = r.split("://", 1)[-1] if "://" in r else r
    q = p.lstrip("/")
    if "://" not in p and (q == bare or q.startswith(bare.rstrip("/") + "/")):
        return f"{r.split('://', 1)[0]}://{q}"
    return p


def glob(pattern: str) -> list[str]:
    """Store paths matching a store-relative glob pattern (e.g. `"<slug>/*book_content.md"`)."""
    return sorted(_with_root(p) for p in fs().glob(path(pattern)))


def ls(rel: str | os.PathLike = "") -> list[str]:
    return sorted(_with_root(p) for p in fs().ls(path(rel), detail=False))


def makedirs(rel: str | os.PathLike) -> None:
    fs().makedirs(path(rel), exist_ok=True)
    local_path(rel).mkdir(parents=True, exist_ok=True)


def remove(rel: str | os.PathLike) -> None:
    p = path(rel)
    if fs().exists(p):
        fs().rm(p)
    lp = local_path(rel)
    if lp.is_file():
        lp.unlink()


def copy(src: str | os.PathLike, dst: str | os.PathLike) -> None:
    _ensure_parent(path(dst))
    fs().cp_file(path(src), path(dst))
    _mirror_copy(src, dst)


def move(src: str | os.PathLike, dst: str | os.PathLike) -> None:
    copy(src, dst)
    remove(src)


def put(local_file: str | os.PathLike, rel: str | os.PathLike) -> None:
    """Upload a local file into the store at `rel`."""
    write_bytes(rel, Path(local_file).read_bytes())


def copy_into_store(src: str | os.PathLike, dst: str | os.PathLike) -> None:
    """Copy into the store at `dst`; `src` may be a store path or any local file (e.g. a tmp clip)."""
    s = str(src).replace("\\", "/")
    bases = (root().rstrip("/"), str(local_root()).rstrip("/"), str(Path(DATA_DIR).resolve()).rstrip("/"))
    if any(s.startswith(b + "/") for b in bases):
        copy(relpath(s), dst)
    else:
        put(s, dst)


def get(rel: str | os.PathLike, local_file: str | os.PathLike) -> Path:
    """Download `rel` from the store to a local file."""
    out = Path(local_file)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(read_bytes(rel))
    return out


def relpath(p: str | os.PathLike) -> str:
    """Store-relative posix path for a full store path, local path, or cache path."""
    def norm(x: str) -> str:
        return x.replace("\\", "/").rstrip("/")

    s = norm(str(p))
    try:
        s_resolved = norm(str(Path(p).resolve()))
    except OSError:
        s_resolved = s
    bases = {norm(root()), norm(str(local_root())), norm(str(local_root().resolve())), norm(str(Path(DATA_DIR).resolve()))}
    for base in bases:
        for cand in (s, s_resolved):
            if cand.startswith(base + "/"):
                return cand[len(base) + 1:]
    return s.strip("/")


# --- local view (for middleware, FileResponse, sandbox, pydub, model-supplied paths) ---


def local_root() -> Path:
    """A real local folder holding the data tree: the data folder, or the synced cache."""
    if is_remote():
        return TMP_DIR / CACHE_DIRNAME
    return Path(DATA_DIR)


def local_path(rel: str | os.PathLike = "") -> Path:
    rel = _norm(rel)
    return local_root() / rel if rel else local_root()


def ensure_local(rel: str | os.PathLike) -> Path:
    """A local path for `rel`, downloading it from the store first when the cache lacks it."""
    lp = local_path(rel)
    if is_remote() and not lp.exists():
        get(rel, lp)
    return lp


def sync_down() -> None:
    """Pull the whole bucket into the local cache. No-op unless DATA_STORE is an hf:// bucket."""
    if _protocol(store_uri()) != "hf":
        return
    from huggingface_hub import HfApi

    local_root().mkdir(parents=True, exist_ok=True)
    HfApi().sync_bucket(source=root(), dest=str(local_root()), quiet=True)


def sync_up() -> None:
    """Push local-cache changes (e.g. files the agents wrote) back to the bucket."""
    if _protocol(store_uri()) != "hf":
        return
    from huggingface_hub import HfApi

    if local_root().is_dir():
        HfApi().sync_bucket(source=str(local_root()), dest=root(), quiet=True)


# --- internals -------------------------------------------------------------------------


def _mirror(rel: str | os.PathLike, data: bytes, append: bool) -> None:
    """Keep the local cache coherent with a store write (remote mode only)."""
    if not is_remote():
        return
    lp = local_path(rel)
    lp.parent.mkdir(parents=True, exist_ok=True)
    with open(lp, "ab" if append else "wb") as f:
        f.write(data)


def _mirror_copy(src: str | os.PathLike, dst: str | os.PathLike) -> None:
    if not is_remote():
        return
    lp_src, lp_dst = local_path(src), local_path(dst)
    if lp_src.is_file():
        lp_dst.parent.mkdir(parents=True, exist_ok=True)
        lp_dst.write_bytes(lp_src.read_bytes())
