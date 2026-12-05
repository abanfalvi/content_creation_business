from pathlib import Path

from langchain.agents import create_agent
from langchain.agents.middleware import dynamic_prompt, ModelFallbackMiddleware
from langchain_openrouter import ChatOpenRouter
from langgraph.config import get_config

from ...models import REPORT_WRITER_MODEL, track, FALLBACK_MODEL, versioned_prompt, prompt_link
from ...qa_chat.tools import QAChatAgentTools
from .tools import ReportAgentContext, ReportWriterTools

SYSTEM_PROMPT, SYSTEM_PROMPT_VERSION = versioned_prompt("report_writer/system", Path(__file__).parent / "prompt.md")

all_tools = [
    QAChatAgentTools.keyword_search_sources,
    QAChatAgentTools.semantic_search_sources,
    QAChatAgentTools.read_full_source,
    ReportWriterTools.read_book_digest
]


@dynamic_prompt
def _prompt_with_context(_request) -> str:
    """Append the turn's selected-source note to the static system prompt.

    Read from the run config so it is never written into the persisted thread and is recomputed each turn.
    """
    source_selection = (get_config().get("configurable") or {}).get("source_selection") or ""
    user_description = (get_config().get("configurable") or {}).get("user_description") or ""
    return "\n\n".join(part for part in (SYSTEM_PROMPT, source_selection, user_description) if part)


def build_report_writer_model(model_name: str = REPORT_WRITER_MODEL) -> ChatOpenRouter:
    return ChatOpenRouter(model=model_name, temperature=0.3, timeout=180000)


def build_report_writer_agent(model):
    return track(create_agent(
        model,
        tools=all_tools,
        system_prompt=SYSTEM_PROMPT,
        middleware=[
            prompt_link(SYSTEM_PROMPT_VERSION),
            _prompt_with_context,
            ModelFallbackMiddleware(
                first_model=build_report_writer_model(FALLBACK_MODEL)
            )
        ],
        context_schema=ReportAgentContext
    ))
