import re
from pathlib import Path

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, dynamic_prompt, ModelFallbackMiddleware
from langchain_core.messages import HumanMessage
from langchain_openrouter import ChatOpenRouter
from langgraph.config import get_config

from ...services import figures
from ..models import CHAT_MODEL, track, FALLBACK_MODEL, versioned_prompt, prompt_link
from .guardrail import check_grounding, is_feedback
from .tools import MODES, QAChatAgentTools, mode_of

SYSTEM_PROMPT, SYSTEM_PROMPT_VERSION = versioned_prompt("qa_chat/system", Path(__file__).parent / "prompt.md")


def _prompt_for(mode: str) -> str:
    """The system prompt for one mode. In prompt.md, text meant for a single mode, such as a tool the other mode lacks, sits
    between an `<!-- agent-only -->` or `<!-- qa-only -->` line and its closing `<!-- /... -->` line."""
    other = "qa" if mode == "agent" else "agent"
    text = re.sub(rf"<!-- {other}-only -->\n.*?<!-- /{other}-only -->\n", "", SYSTEM_PROMPT, flags=re.S)
    return re.sub(rf"<!-- /?{mode}-only -->\n", "", text)


PROMPTS = {mode: _prompt_for(mode) for mode in MODES}

QA_TOOLS = [
    QAChatAgentTools.keyword_search_sources,
    QAChatAgentTools.semantic_search_sources,
    QAChatAgentTools.read_full_source,
    QAChatAgentTools.update_user_preference,
    QAChatAgentTools.forget_user_preference,
]
AGENT_TOOLS = QA_TOOLS + [
    QAChatAgentTools.grep_sources,
    QAChatAgentTools.make_diagram,
    QAChatAgentTools.make_demo,
]
TOOLS = {"qa": QA_TOOLS, "agent": AGENT_TOOLS}


@dynamic_prompt
def _prompt_with_context(_request) -> str:
    """Append the turn's selected-source note (built in ChatEngine.stream) to the static system prompt.

    Read from the run config so it is never written into the persisted thread and is recomputed each turn.
    """
    note = (get_config().get("configurable") or {}).get("source_note") or ""
    preference_note = (get_config().get("configurable") or {}).get("preference_note") or ""
    figure_note = (get_config().get("configurable") or {}).get("figure_note") or ""
    return "\n\n".join(part for part in (note, PROMPTS[mode_of(get_config())], preference_note, figure_note) if part)


class ModeTools(AgentMiddleware):
    """Shows the model the tools of the chat's mode. The Agent-only tools also refuse to run if QA mode calls one anyway."""

    def _adapted(self, request):
        return request.override(tools=TOOLS[mode_of(get_config())])

    def wrap_model_call(self, request, handler):
        return handler(self._adapted(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._adapted(request))


def _without_old_pictures(messages: list) -> list:
    """The messages sent to the model. A figure's picture is included only in the turn that delivers it.

    The thread keeps every picture, so the history stays complete. Resending them with each later question would fill the
    context window."""
    turn_start = max((i for i, m in enumerate(messages) if isinstance(m, HumanMessage) and not is_feedback(m)), default=-1)
    shown = []
    for i, m in enumerate(messages):
        if i != turn_start and figures.is_delivery(m) and _has_picture([m]):
            text = " ".join(b.get("text", "") for b in m.content if b.get("type") == "text")
            m = m.model_copy(update={"content": text + "\n\nThe picture is no longer attached to this message."})
        shown.append(m)
    return shown


def _has_picture(messages: list) -> bool:
    return any(isinstance(m.content, list) and any(b.get("type") == "image_url" for b in m.content) for m in messages)


class OnlyNewPictures(AgentMiddleware):
    """Sends a figure's picture only in the turn that delivers it, and uses a model that accepts images for that turn."""

    def __init__(self, vision_model) -> None:
        super().__init__()
        self.vision_model = vision_model

    def _adapted(self, request):
        messages = _without_old_pictures(request.messages)
        if _has_picture(messages):  # the chat model does not accept images
            return request.override(messages=messages, model=self.vision_model)
        return request.override(messages=messages)

    def wrap_model_call(self, request, handler):
        return handler(self._adapted(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._adapted(request))


def build_qa_chat_model(model_name: str = CHAT_MODEL) -> ChatOpenRouter:
    return ChatOpenRouter(model=model_name, temperature=0.3, timeout=180000)


def build_qa_chat_agent(model, checkpointer, vision_model=None):
    return track(create_agent(
        model,
        tools=AGENT_TOOLS,
        system_prompt=SYSTEM_PROMPT,
        middleware=[
            prompt_link(SYSTEM_PROMPT_VERSION),
            _prompt_with_context,
            ModeTools(),
            OnlyNewPictures(vision_model or build_qa_chat_model(FALLBACK_MODEL)),
            check_grounding,
            ModelFallbackMiddleware(
                first_model=build_qa_chat_model(FALLBACK_MODEL)
            )
        ],
        checkpointer=checkpointer,
    ))
