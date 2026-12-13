from typing import Literal

from langchain.tools import ToolRuntime, tool
from langchain_core.messages import ToolMessage
from langgraph.types import Command, interrupt

from podcast_generation import data_store
from podcast_generation.services.formats import read_brief
from podcast_generation.settings import SKILLS_DIR

from ..expert_builder_agent.agent import expert_builder_agent
from ..script_drafter_agent.agent import script_drafter_agent
from ..script_planner_agent.agent import script_planner_agent
from ..utils import get_book_path
from .state import MultiAgentState


def _with_brief(query: str, slug: str) -> str:
    """The query with the run's episode brief (format and custom instructions) appended, if the run has one.

    Done here, in code, because the director model only paraphrases what it passes on."""
    brief = read_brief(slug)
    return f"{query}\n\n{brief}" if brief else query

class DirectorTools:
    "List of tools for the Content Director agent"

    @tool("build_expert_profile")
    @staticmethod
    def call_expert_builder_agent(query: str, runtime: ToolRuntime[None, MultiAgentState]):
        "Create an expert persona for the book"
        book_title = runtime.state.get("book_title", "")
        title = get_book_path(book_title)

        result = expert_builder_agent.invoke({"messages": [{"role": "user", "content": _with_brief(query, title)}], "book_title": book_title}, config={"configurable": {"thread_id": f"{runtime.execution_info.thread_id}::expert_builder"}})
        summary = result["messages"][-1].content

        persona_content = data_store.read_text(f"{title}/expert_persona.md")
        return Command(
            update={
                "messages": [
                    ToolMessage(
                        content=f"{summary}\n\n---\nCurrent persona:\n{persona_content}",
                        tool_call_id=runtime.tool_call_id,
                    )
                ],
                "active_agent": "review_expert_profile",
            }
        )

    @tool("draft_script")
    @staticmethod
    def call_script_drafter_agent(query: str, runtime: ToolRuntime[None, MultiAgentState], replan: bool = False):
        "Draft the script for the next podcast episode from the Script Planner's cited plan. The planner runs automatically only when no plan exists yet. Set replan=True to rebuild the plan first: after the expert persona changed, or when feedback says the episode covers the wrong ideas, misses material or lacks depth. Leave it False for revisions of prose, structure or pacing, which reuse the existing plan."
        thread_id = runtime.execution_info.thread_id
        book_title = runtime.state.get("book_title", "")
        title = get_book_path(book_title)
        plan_rel = f"{title}/script_plan.md"
        if replan or not data_store.exists(plan_rel):
            plan_request = f"Plan the script for the next book: {book_title}"
            if replan:
                plan_request += f"\n\nA plan may already exist and it needs rework. Reason and instructions:\n{query}"
            _ = script_planner_agent.invoke({"messages": [{"role": "user", "content": _with_brief(plan_request, title)}], "book_title": book_title}, config={"configurable": {"thread_id": f"{thread_id}::script_planner"}})
            data_store.sync_up()  # the planner's file backend writes to the local root; push it to the store
        result = script_drafter_agent.invoke({"messages": [{"role": "user", "content": _with_brief(query, title)}], "book_title": book_title}, config={"configurable": {"thread_id": f"{thread_id}::script_drafter"}})

        return Command(
            update={
                "messages": [
                    ToolMessage(
                        content=result["messages"][-1].content,
                        tool_call_id=runtime.tool_call_id,
                    )
                ],
                "active_agent": "human_review",
            }
        )

    @tool
    @staticmethod
    def update_specialist_skills(agent_name: Literal["expert_builder_agent", "script_drafter_agent"], skill_name: str, updated_skill: str) -> str:
        "Use this tool when you need to refine any of the skills your specialist agents are using because they still produced undesired step even though there is a skill about it"
        path = SKILLS_DIR / "content_skills" / f"{agent_name}/{skill_name}.md"
        with open(path, "w") as f:
            f.write(updated_skill)
        return f"{skill_name} under {agent_name} as been updated successfully"

    @tool("human_review")
    @staticmethod
    def human_review(runtime: ToolRuntime[None, MultiAgentState]):
        "Pause the workflow for the user's approve/reject decision on the drafted script"
        book_title = runtime.state.get("book_title")
        title = get_book_path(book_title)
        script_content = data_store.read_text(f"{title}/script.md")

        decision = interrupt({
            "action_requests": [{
                "name": "human_review",
                "args": {},
                "description": (
                    f"Review the drafted script for '{book_title}'. Resume with "
                    "{'approved': True} to accept, or "
                    "{'approved': False, 'feedback': '<what needs to change>'} to send it back.\n\n"
                    f"---\n{script_content}"
                ),
            }],
        })

        if decision.get("approved"):
            return Command(update={
                "messages": [ToolMessage(content="Script approved by the user.", tool_call_id=runtime.tool_call_id)],
                "active_agent": "approved",
            })

        feedback = decision.get("feedback") or "No specific feedback was given."
        return Command(update={
            "messages": [ToolMessage(content=f"Script rejected by the user. Feedback: {feedback}", tool_call_id=runtime.tool_call_id)],
            "active_agent": "full_flexibility",
        })
