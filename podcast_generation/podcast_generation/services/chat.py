import asyncio
import logging
import re
from contextlib import AsyncExitStack
from typing import AsyncIterator, Sequence

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_openrouter import ChatOpenRouter
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from podcast_generation.agents.qa_chat.agent import build_qa_chat_agent, build_qa_chat_model
from podcast_generation.agents.qa_chat.agent import build_qa_chat_model as build_chat_model
from podcast_generation.agents.qa_chat.guardrail import is_feedback
from podcast_generation.agents.qa_chat.tools import slug_for_model
from podcast_generation.agents.models import CHAT_MODEL, CHAT_TITLE_MODEL, FALLBACK_MODEL, track_call
from podcast_generation.settings import checkpoint_db

from . import db, figures, llm_usage, notebooks
from .context_usage import context_window, count_context_tokens
from . import preferences

log = logging.getLogger(__name__)


_MARKER = re.compile(r"\[\[([^\[\]]+)\]\]")

DEFAULT_SESSION_TITLE = "New chat"

_TITLE_PROMPT = (
    "You name chat conversations. Write a title for a new conversation from the user's question and the "
    "assistant's answer below, so the title says what the conversation is actually about. "
    "At most 8 words, in the same language as the question. Reply with only the title: no quotes, no explanation, "
    "no trailing punctuation."
)


def build_vision_model() -> ChatOpenRouter:
    """The model for the turn that delivers a figure, because the chat model does not accept images."""
    return build_qa_chat_model(FALLBACK_MODEL)


def build_title_model() -> ChatOpenRouter:
    """The cheap one-shot model that names a chat after its first message."""
    return ChatOpenRouter(model=CHAT_TITLE_MODEL, temperature=0.2, max_tokens=1024, timeout=15_000)


def clean_title(text: str, max_words: int = 8) -> str:
    """A model reply as a title: surrounding quotes off, whitespace collapsed, at most `max_words` words."""
    return " ".join(text.strip().strip("\"'").split()[:max_words])


def _cited_refs(text: str) -> list[str]:
    """References cited in an answer as [[ref]] (or [[ref, ref]]), in order of first appearance."""
    refs = (r.strip() for m in _MARKER.finditer(text) for r in re.split(r"[,;]", m.group(1)))
    return list(dict.fromkeys(r for r in refs if r))


def _hits_by_ref(messages: list) -> dict[str, dict]:
    """Every passage the agent has retrieved in this thread so far, keyed by the reference it cites them with."""
    known: dict[str, dict] = {}
    for m in messages:
        if isinstance(m, ToolMessage) and isinstance(m.artifact, list):
            for h in m.artifact:
                if isinstance(h, dict) and h.get("ref"):
                    known.setdefault(h["ref"], {
                        "ref": h["ref"],
                        "kind": h.get("kind", "chunk"),
                        "title": h.get("title", ""),
                        "chapter": h.get("chapter", ""),
                        "text": h.get("text", ""),
                    })
    return known


def _cited_sources(text: str, known: dict[str, dict]) -> list[dict]:
    """The passages an answer cites, in citation order. Unknown (invented) references are dropped."""
    return [known[r] for r in _cited_refs(text) if r in known]


async def _usage(messages: list) -> dict:
    return {"used": count_context_tokens(messages), "window": await context_window(CHAT_MODEL)}


def _thread(session_id: str) -> str:
    return f"chat:{session_id}"


def source_note(selected: Sequence[dict], unindexed: Sequence[str]) -> str:
    """A short system-prompt note naming the selected sources, so the model can fetch one it has not seen yet.

    The list is rebuilt every turn from the current selection, so it always matches what the user has ticked.
    """
    if not selected:
        return ""
    short = set(unindexed)
    lines = []
    for s in selected:
        kind = "video transcript" if s.get("kind") == "youtube" else "book"
        if s["slug"] in short:
            lines.append(f'- "{s["title"]}" ({kind}; no search index, so read it whole with read_full_source, slug: {slug_for_model(s["slug"])})')
        else:
            lines.append(f'- "{s["title"]}" ({kind})')
    return (
        "# Sources selected for this conversation\n"
        "The user has selected the sources below. When you need something from one that is not already in the "
        "conversation above, retrieve it with the search tools; read the short ones (marked below) whole with "
        "read_full_source using the given slug.\n" + "\n".join(lines)
    )


class ChatEngine:
    """Owns the chat agent and its checkpoint connection. Created lazily on first use."""

    def __init__(self) -> None:
        self._stack = AsyncExitStack()
        self._lock = asyncio.Lock()
        self._turn_locks: dict[str, asyncio.Lock] = {}  # one turn at a time per chat, so a user turn and a figure turn never overlap
        self._saver: AsyncSqliteSaver | None = None
        self._agent = None

    async def _ensure(self):
        async with self._lock:
            if self._agent is None:
                self._saver = await self._stack.enter_async_context(
                    AsyncSqliteSaver.from_conn_string(str(checkpoint_db("chat")))
                )
                await self._saver.setup()  # the tables are otherwise only created by the first checkpoint write
                self._agent = build_qa_chat_agent(build_chat_model(), self._saver, build_vision_model())
        return self._agent

    async def aclose(self) -> None:
        await self._stack.aclose()
        self._agent = self._saver = None

    def _turn_lock(self, session_id: str) -> asyncio.Lock:
        return self._turn_locks.setdefault(session_id, asyncio.Lock())

    async def stream(
        self, session_id: str, message: str, selected_sources: Sequence[dict], notebook_id, unindexed_slugs: Sequence[str] = (),
        mode: str = "agent",
    ) -> AsyncIterator[dict]:
        """Run one turn and yield UI events: status / token / sources / context / done / error.

        Answer tokens are held back while the model generates and streamed only once the grounding
        guardrail has passed the answer, so a rejected answer never reaches the client. Only tool-call
        status ("Searching your sources…") streams live during the turn.

        `selected_sources` are the ready source rows (slug, title, kind) the user has selected; `unindexed_slugs`
        are the subset with no search index (short transcripts), which the agent reads whole. `mode` is "qa", where
        the agent searches and answers, or "agent", where it can also grep the sources and start figures."""
        async with self._turn_lock(session_id):
            cost = llm_usage.CostCallback()  # every model call of the turn: the agent, the guardrail and its retries, the chat's name
            with llm_usage.charging(cost):
                try:
                    async for event in self._turn(session_id, HumanMessage(message), selected_sources, notebook_id, unindexed_slugs, cost, name_from=message, mode=mode):
                        yield event
                finally:  # a failed or abandoned turn has cost money too; nothing to add if the turn already recorded its cost
                    llm_usage.store("sessions", session_id, cost)

    async def stream_figure(
        self, session_id: str, figure_id: str, selected_sources: Sequence[dict], notebook_id, unindexed_slugs: Sequence[str] = (),
    ) -> AsyncIterator[dict]:
        """Send a finished or failed figure to the agent and stream the turn in which it tells the user. A `figure` event with
        the card comes first, then the usual events. Only `done` comes back if the figure is still being drawn or was
        already delivered, for example by another tab. The browser calls this when it sees a figure finish, so the user
        does not have to write anything."""
        async with self._turn_lock(session_id):
            # claim and release run without await: a disconnect cancels the request, and an await could then lose either one
            figure = figures.claim_delivery(figure_id)
            if figure is None:
                yield {"type": "done"}
                return
            delivered = False
            try:
                message = await asyncio.to_thread(figures.delivery_message, figure)  # renders the picture
                yield {"type": "figure", "figure": figures.public(figure)}
                cost = llm_usage.CostCallback()
                with llm_usage.charging(cost):
                    try:
                        async for event in self._turn(
                            session_id, message, selected_sources, notebook_id, unindexed_slugs, cost, name_from=None, figure_delivery=True,
                        ):
                            delivered = delivered or event["type"] == "done"
                            yield event
                    finally:
                        llm_usage.store("sessions", session_id, cost)
            finally:
                if not delivered:  # the turn failed or the client left, so allow another delivery
                    figures.release_delivery(figure_id)

    async def _turn(
        self, session_id: str, message: HumanMessage, selected_sources: Sequence[dict], notebook_id, unindexed_slugs: Sequence[str],
        cost: llm_usage.CostCallback, *, name_from: str | None, figure_delivery: bool = False, mode: str = "agent",
    ) -> AsyncIterator[dict]:
        """`stream` without the cost bookkeeping around it. `name_from` is the user message used to name a new chat. It is
        None for a turn that is not a question, which never names the chat."""
        config = {"configurable": {
            "thread_id": _thread(session_id),
            "source_slugs": [s["slug"] for s in selected_sources],
            "unindexed_slugs": list(unindexed_slugs),
            "source_note": source_note(selected_sources, unindexed_slugs),
            "notebook_id": notebook_id,
            "session_id": session_id,
            "preference_note": preferences.render_note(notebook_id),
            "mode": mode,
            "figure_note": figures.running_note(session_id) if mode == "agent" else "",  # QA mode cannot start figures
            "figure_delivery": figure_delivery,  # tells the grounding guardrail that no user question started this turn
            },
            "metadata": {
                "job_id": session_id,
                "format": "chat",
                "notebook_id": notebook_id,
                "tags": ["chat"]
            }
        }
        try:
            agent = await self._ensure()
            held: list[str] = []  # the current answer's tokens, released only once the guardrail passes
            async for chunk, meta in agent.astream({"messages": [message]}, config, stream_mode="messages"):
                if isinstance(chunk, HumanMessage) and is_feedback(chunk):
                    # the grounding guardrail sent this answer back: nothing of it was streamed, just drop it
                    held.clear()
                    yield {"type": "status", "text": "Reworking the answer…"}
                    continue
                if not isinstance(chunk, AIMessage):
                    if isinstance(chunk, ToolMessage):
                        held.clear()  # tool results: the model call before them was not the final answer
                    continue
                if meta.get("langgraph_node") == "tools":
                    continue
                calls = getattr(chunk, "tool_call_chunks", None) or chunk.tool_calls or []  # chunks stream them; whole messages carry tool_calls
                names = [tc["name"] for tc in calls if tc.get("name")]
                if names:
                    status_of = {"make_diagram": "Starting the diagram…", "make_demo": "Starting the demo…"}
                    text = next((status_of[n] for n in names if n in status_of), "Searching your sources…")
                    yield {"type": "status", "text": text}
                    continue
                text = str(chunk.text)
                if text:
                    held.append(text)  # held back, not streamed: the guardrail runs after this model call
            await asyncio.to_thread(llm_usage.record, "sessions", session_id, cost)  # streamed calls are priced here
            state = await agent.aget_state(config)
            messages = state.values.get("messages", [])
            # The graph has ended, so the guardrail passed the last answer (or ran out of retries): stream it now.
            answer = "".join(held)
            for word in re.findall(r"\S+\s*", answer):
                yield {"type": "token", "text": word}
            yield {"type": "context", **await _usage(messages)}
            yield {"type": "sources", "sources": _cited_sources(answer, _hits_by_ref(messages))}  # the cited passages, right before done
            yield {"type": "done"}
            if name_from is not None:
                await name_session(session_id, name_from, answer)  # name a fresh chat from the whole first turn
        except Exception as exc:  # noqa: BLE001 - reported to the client as an error event
            log.exception("Chat turn failed")
            yield {"type": "error", "message": str(exc) or type(exc).__name__}
            if name_from is not None:
                await name_session(session_id, name_from)  # a failed turn is still named, from the question alone

    async def history(self, session_id: str) -> list[dict]:
        agent = await self._ensure()
        state = await agent.aget_state({"configurable": {"thread_id": _thread(session_id)}})
        out: list[dict] = []
        retrieved: list = []  # the thread so far: later answers may cite passages retrieved in earlier turns
        cards: list[dict] = []  # delivered figures, shown above the reply that describes them
        for m in (state.values or {}).get("messages", []):
            retrieved.append(m)
            if figures.is_delivery(m):
                figure = figures.get_figure(m.additional_kwargs.get("figure_id", ""))
                if figure is not None:
                    cards.append(figures.public(figure))
            elif isinstance(m, HumanMessage) and not is_feedback(m):
                out.append({"role": "user", "text": str(m.text)})  # the guardrail's own send-backs are not user messages
            elif isinstance(m, AIMessage) and not m.tool_calls and str(m.text):
                item = {"role": "assistant", "text": str(m.text), "sources": _cited_sources(str(m.text), _hits_by_ref(retrieved))}
                if cards:
                    item["figures"], cards = cards, []
                out.append(item)
        return out

    async def context_usage(self, session_id: str) -> dict:
        """Tokens the chat has used so far and the model's context window."""
        agent = await self._ensure()
        state = await agent.aget_state({"configurable": {"thread_id": _thread(session_id)}})
        return await _usage((state.values or {}).get("messages", []))

    async def delete_thread(self, session_id: str) -> None:
        await self._ensure()
        assert self._saver is not None
        await self._saver.adelete_thread(_thread(session_id))


# --- session list (app database) -------------------------------------------------------

def create_session(notebook_id: str, title: str = DEFAULT_SESSION_TITLE) -> dict:
    sid = db.new_id()
    ts = db.now()
    db.insert("sessions", {"id": sid, "notebook_id": notebook_id, "title": title, "created_at": ts, "updated_at": ts})
    notebooks.touch(notebook_id)
    return get_session(sid)


def get_session(session_id: str) -> dict | None:
    return db.one("SELECT * FROM sessions WHERE id = ?", [session_id])


def list_sessions(notebook_id: str) -> list[dict]:
    return db.query("SELECT * FROM sessions WHERE notebook_id = ? ORDER BY updated_at DESC", [notebook_id])


def touch_session(session_id: str) -> None:
    """Bump the session to the top of the list (and its notebook on the home page)."""
    db.update("sessions", "id", session_id, updated_at=db.now())
    session = get_session(session_id)
    if session:
        notebooks.touch(session["notebook_id"])


@track_call(name="chat.name_session_llm", tags=["chat", "title"])
async def _ainvoke_title_model(model, messages: list):
    """The chat-naming call as its own Opik span. Wrapped rather than given LangChain callbacks
    because the test double's `ainvoke` takes no `config` argument."""
    return await model.ainvoke(messages)


async def name_session(session_id: str, first_message: str, answer: str = "") -> None:
    """Name a still-untitled chat after its first turn, with one LLM call (at most 8 words).

    The title is generated from the user's question together with the QA agent's answer to it, so it reflects
    what the chat is about, not just the question. Called when the turn's stream ends. A chat the user renamed
    keeps its name. If the call fails or comes back empty, the chat falls back to being named after the first
    message itself.
    """
    session = get_session(session_id)
    if session is None or session["title"] != DEFAULT_SESSION_TITLE:
        return
    title = ""
    try:
        turn = f"User's question:\n{first_message[:2000]}"
        if answer.strip():
            clean_answer = _MARKER.sub("", answer)[:4000]  # no [[ref]] markers in what the title model reads
            turn += f"\n\nAssistant's answer:\n{clean_answer}"
        reply = await _ainvoke_title_model(build_title_model(), [SystemMessage(_TITLE_PROMPT), HumanMessage(turn)])
        title = clean_title(str(reply.content))
    except Exception:  # noqa: BLE001 - naming is best-effort and must never break the chat
        log.warning("Could not name chat %s from its first turn", session_id, exc_info=True)
    if not title:
        title = " ".join(first_message.split())[:60] or DEFAULT_SESSION_TITLE
    db.update("sessions", "id", session_id, title=title)


def rename_session(session_id: str, title: str) -> dict | None:
    """Give a chat a new title. Returns the updated session, or None if there is no such chat."""
    if get_session(session_id) is None:
        return None
    db.update("sessions", "id", session_id, title=title)
    return get_session(session_id)


def delete_session_row(session_id: str) -> None:
    figures.delete_figures("session_id", session_id)
    db.execute("DELETE FROM sessions WHERE id = ?", [session_id])
