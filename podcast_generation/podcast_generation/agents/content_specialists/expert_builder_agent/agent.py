from pathlib import Path
from typing import Any, List

from langchain.agents import create_agent
from langchain.agents.middleware import (
    AgentMiddleware,
    FilesystemFileSearchMiddleware,
    ModelFallbackMiddleware,
    ToolCallLimitMiddleware,
)
from langchain_openrouter import ChatOpenRouter

from podcast_generation import data_store

from ...models import EXPERT_BUILDER_MODEL, prompt_link, track, versioned_prompt
from ..shared_tools import SharedContentTools
from ..utils import checkpointer
from .state import ExpertBuilderState
from .tools import ExpertProfileTools

SYSTEM_PROMPT, SYSTEM_PROMPT_VERSION = versioned_prompt("expert_builder/system", Path(__file__).parent / "prompt.md")

expert_builder_model = ChatOpenRouter(
    model=EXPERT_BUILDER_MODEL,
    temperature=0.2,
)

# Collect all tools from all step configurations
all_tools = [
    ExpertProfileTools.edit_persona,
    ExpertProfileTools.read_persona,
    SharedContentTools.retrieve_info,
    ExpertProfileTools.append_persona,
    ExpertProfileTools.read_book_digest,
    ExpertProfileTools.read_book_content,
    ExpertProfileTools.load_skill_content,
    ExpertProfileTools.load_available_skills,
    ExpertProfileTools.compact_context_window,
]

middlewares: List[AgentMiddleware[Any, Any, Any]] = [
    prompt_link(SYSTEM_PROMPT_VERSION),
    FilesystemFileSearchMiddleware(
                root_path=str(data_store.local_root()),
        use_ripgrep=True,
    ),
    ModelFallbackMiddleware(
        ChatOpenRouter(model="upstage/solar-pro4", temperature=0.2),
        ChatOpenRouter(model="deepseek/deepseek-v4-flash", temperature=0.2)
    ),
    ToolCallLimitMiddleware(tool_name="compact_context_window", run_limit=3),
]

expert_builder_agent = create_agent(
    expert_builder_model,
    tools=all_tools,
    state_schema=ExpertBuilderState,
    system_prompt=SYSTEM_PROMPT,
    middleware=middlewares,
    checkpointer=checkpointer,
)

expert_builder_agent = track(expert_builder_agent)
