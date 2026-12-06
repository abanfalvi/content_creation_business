import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.tracers.context import register_configure_hook
from openrouter import OpenRouter

from . import db

log = logging.getLogger(__name__)

_LOOKUP_ATTEMPTS = 4  # OpenRouter takes a moment to publish a call's stats
_LOOKUP_WAIT = 1.5  # seconds between attempts
_LOOKUP_WORKERS = 8  # an episode makes one speech call per script line: look them up side by side

# The callback of the run in progress. LangChain attaches it to every model call made in this context (the hook below,
# the mechanism behind `get_usage_metadata_callback`), so nothing has to pass it down; the calls that bypass
# LangChain (see `charge_usage`) find it here too. Contexts are copied into threads and tasks, so a run's helpers see it.
_current: ContextVar["CostCallback | None"] = ContextVar("llm_cost_callback", default=None)


class CostCallback(BaseCallbackHandler):
    """Adds up the price of every model call it sees. One per run (or per stage of a run)."""

    def __init__(self) -> None:
        self.total = 0.0
        self.unpriced: list[str] = []  # generation ids of calls whose reply carried no price
        self._lock = threading.Lock()  # calls of one run can finish on different threads

    def on_llm_end(self, response, **kwargs) -> None:
        for generations in response.generations:
            for generation in generations:
                meta = getattr(getattr(generation, "message", None), "response_metadata", None) or {}
                self.price(meta.get("cost"), meta.get("id"))

    def price(self, cost: float | None, gen_id: str | None = None) -> None:
        """Count one call: by its price if the reply carried it, else by its generation id to be looked up later."""
        with self._lock:
            if cost is not None:  # 0 is a real price (a free model)
                self.total += cost
            elif isinstance(gen_id, str) and gen_id.startswith("gen-"):  # an OpenRouter generation id
                self.unpriced.append(gen_id)

    def take_total(self) -> float:
        """The sum so far, which is then reset so it is never stored twice."""
        with self._lock:
            total, self.total = self.total, 0.0
        return total

    def take_unpriced(self) -> list[str]:
        with self._lock:
            ids, self.unpriced = self.unpriced, []
        return ids

    def add(self, cost: float) -> None:
        with self._lock:
            self.total += cost


register_configure_hook(_current, inheritable=True)


@contextmanager
def charging(cb: CostCallback):
    """Everything the model does in this block, in the calling thread and the ones it starts, is added to `cb`.

    LangChain model calls are priced from their replies; calls made straight through the OpenRouter SDK report
    themselves with `charge_usage` or `charge_generation`. Calls made outside any such block are not counted.
    """
    _current.set(cb)  # set/clear, not reset(token): an async generator can be closed from another context
    try:
        yield cb
    finally:
        _current.set(None)


def charge_usage(response) -> None:
    """Count a raw OpenRouter SDK response (embeddings, rerank, speech-to-text, decisions) by its `usage.cost`."""
    cb = _current.get()
    if cb is not None:
        cost = getattr(getattr(response, "usage", None), "cost", None)
        # The SDK's optional fields can hold an UNSET marker instead of None: only a number is a price.
        cb.price(cost if isinstance(cost, (int, float)) else None)


def charge_generation(gen_id: str | None) -> None:
    """Count a call whose reply has no price (text-to-speech returns audio) by its generation id, looked up later."""
    cb = _current.get()
    if cb is not None and gen_id:
        cb.price(None, gen_id)


def _generation_cost(gen_id: str) -> float | None:
    """What OpenRouter charged for one call, or None if it cannot say (then the call is left out of the sum)."""
    try:
        with OpenRouter(api_key=os.environ.get("OPENROUTER_API_KEY")) as client:
            for attempt in range(_LOOKUP_ATTEMPTS):
                try:
                    return float(client.generations.get_generation(id=gen_id).data.total_cost)
                except Exception:  # noqa: BLE001 - usually "not published yet": wait and ask again
                    if attempt == _LOOKUP_ATTEMPTS - 1:
                        raise
                    time.sleep(_LOOKUP_WAIT)
    except Exception:  # noqa: BLE001 - a missing price must never break the run it belongs to
        log.warning("Could not look up the cost of %s", gen_id, exc_info=True)
    return None


def settle(cb: CostCallback) -> None:
    """Price the calls whose reply carried none. Blocking (a web request per call): from async code, use a thread."""
    ids = cb.take_unpriced()
    if not ids:
        return
    with ThreadPoolExecutor(max_workers=min(_LOOKUP_WORKERS, len(ids))) as pool:
        for cost in pool.map(_generation_cost, ids):
            if cost is not None:
                cb.add(cost)


def store(table: str, row_id: str, cb: CostCallback) -> None:
    """Add what the callback has seen so far to the row's `llm_cost`. Quick and safe to call twice."""
    if table not in db.COST_TABLES:
        raise ValueError(f"{table} does not keep a cost")
    amount = cb.take_total()
    if amount:
        db.execute(f"UPDATE {table} SET llm_cost = llm_cost + ? WHERE id = ?", [amount, row_id])


def record(table: str, row_id: str, cb: CostCallback) -> None:
    """`settle`, then `store`: the end of a run. Blocking; call it from a worker thread."""
    try:
        settle(cb)
    finally:
        store(table, row_id, cb)


def notebook_costs(notebook_id: str) -> dict:
    """What each chat, report, infographic and episode run of a notebook has cost, newest first, for the cost dialog."""
    chats = db.query(
        "SELECT id, title, llm_cost AS cost, created_at FROM sessions WHERE notebook_id = ? ORDER BY created_at DESC",
        [notebook_id],
    )
    reports = db.query(
        "SELECT id, title, format, status, llm_cost AS cost, created_at FROM reports WHERE notebook_id = ? "
        "ORDER BY created_at DESC, rowid DESC",
        [notebook_id],
    )
    infographics = db.query(
        "SELECT id, title, status, llm_cost AS cost, created_at FROM infographics WHERE notebook_id = ? "
        "ORDER BY created_at DESC, rowid DESC",
        [notebook_id],
    )
    runs = db.query(
        "SELECT j.id, j.status, j.result, j.llm_cost AS cost, j.created_at, s.title AS source_title "
        "FROM jobs j LEFT JOIN sources s ON s.slug = j.slug "
        "WHERE j.notebook_id = ? AND j.kind = 'generate' ORDER BY j.created_at DESC",
        [notebook_id],
    )
    podcasts = []
    for run in runs:
        result = run["result"] or {}
        title = result.get("episode_title") or result.get("title") or run["source_title"] or "Episode"
        podcasts.append({"id": run["id"], "title": title, "status": run["status"], "cost": run["cost"], "created_at": run["created_at"]})
    total = sum(row["cost"] for row in (*chats, *reports, *infographics, *podcasts))
    return {"total": total, "chats": chats, "reports": reports, "infographics": infographics, "podcasts": podcasts}
