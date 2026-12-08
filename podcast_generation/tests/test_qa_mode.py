"""The chat's QA / Agent selector. In QA mode the agent is not shown grep or the diagram and demo tools, and cannot use them."""
import pytest
from conftest import nb_url
from langchain_core.messages import AIMessage, SystemMessage
from test_chat import ANSWER, ScriptedModel, add_ready_source, sse_events, use_model

from podcast_generation.agents.qa_chat import agent as qa_agent
from podcast_generation.agents.qa_chat.tools import NOT_IN_QA_MODE, QAChatAgentTools
from podcast_generation.services import chat, figures


class Recorder(ScriptedModel):
    """Records the tools it was offered and the system prompt it got."""

    offered: list[str] = []
    prompts: list[str] = []

    def bind_tools(self, tools, **kwargs):
        self.offered = [getattr(t, "name", None) or t["function"]["name"] for t in tools]
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.prompts = [str(m.content) for m in messages if isinstance(m, SystemMessage)]
        return super()._generate(messages, stop, run_manager, **kwargs)


@pytest.fixture()
def setup(client, monkeypatch):
    add_ready_source(client, monkeypatch)
    use_model(monkeypatch, ANSWER)
    recorder = Recorder(script=[ANSWER])
    monkeypatch.setattr(chat, "build_chat_model", lambda: recorder)
    session = client.post(nb_url(client, "chat/sessions")).json()

    def send(**extra):
        body = {"message": "What is deep work?", "source_slugs": ["deep_work"], **extra}
        return sse_events(client.post(f"/api/chat/sessions/{session['id']}/messages", json=body))

    send.recorder, send.session = recorder, session
    return send


def test_qa_mode_hides_the_agent_only_tools_and_their_prompt(setup):
    assert setup(mode="qa")[-1]["type"] == "done"
    assert set(setup.recorder.offered) == {
        "keyword_search_sources", "semantic_search_sources", "read_full_source", "update_user_preference", "forget_user_preference",
    }
    prompt = " ".join(setup.recorder.prompts)
    assert "grep_sources" not in prompt and "make_diagram" not in prompt and "# Diagrams" not in prompt
    assert "make_demo" not in prompt and "# Interactive demos" not in prompt
    assert "switch the chat to Agent mode" in prompt  # it can tell the user why a diagram is not possible
    assert "<!--" not in prompt


@pytest.mark.parametrize("extra", [{"mode": "agent"}, {}])  # a request with no mode is an Agent run, as before the selector
def test_agent_mode_sees_everything(setup, extra):
    assert setup(**extra)[-1]["type"] == "done"
    assert set(setup.recorder.offered) == {t.name for t in qa_agent.AGENT_TOOLS} and len(setup.recorder.offered) == 8
    prompt = " ".join(setup.recorder.prompts)
    assert "grep_sources" in prompt and "make_diagram" in prompt and "# Diagrams" in prompt
    assert "make_demo" in prompt and "# Interactive demos" in prompt
    assert "switch the chat to Agent mode" not in prompt and "<!--" not in prompt


def test_an_unknown_mode_is_refused(client, setup):
    response = client.post(
        f"/api/chat/sessions/{setup.session['id']}/messages", json={"message": "hi", "source_slugs": ["deep_work"], "mode": "root"},
    )
    assert response.status_code == 422


def test_the_figures_being_drawn_are_only_mentioned_in_agent_mode(client, setup):
    figures.start_figure(setup.session["id"], client.nb, "Habit loop", "A loop", figure_id="abc")
    setup(mode="qa")
    assert "Habit loop" not in " ".join(setup.recorder.prompts)
    setup(mode="agent")
    assert "Habit loop" in " ".join(setup.recorder.prompts)


class Runtime:
    def __init__(self, mode, session_id="s", notebook_id=None):
        self.config = {"configurable": {"mode": mode, "session_id": session_id, "notebook_id": notebook_id, "source_slugs": ["deep_work"]}}
        self.state = {"messages": []}
        self.tool_call_id = "call_x"


def test_an_agent_only_tool_refuses_to_run_in_qa_mode_even_if_called(client, monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "test")
    launched = []
    monkeypatch.setattr(figures, "launch", launched.append)
    assert QAChatAgentTools.make_diagram.func(title="T", brief="B", runtime=Runtime("qa")) == NOT_IN_QA_MODE
    assert QAChatAgentTools.make_demo.func(title="T", brief="B", runtime=Runtime("qa")) == NOT_IN_QA_MODE
    assert QAChatAgentTools.grep_sources.func(pattern="x", runtime=Runtime("qa")) == (NOT_IN_QA_MODE, [])
    assert launched == [] and figures.list_figures("s") == []


def test_the_prompt_for_each_mode_has_no_stray_markers():
    for mode, prompt in qa_agent.PROMPTS.items():
        assert "<!--" not in prompt, mode
