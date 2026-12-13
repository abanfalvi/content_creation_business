"""Tests for figures, the diagrams and demos made in the background, and their delivery to the chat agent."""
import anyio
import pytest
from conftest import nb_url
from langchain_core.messages import AIMessage, HumanMessage
from test_chat import ScriptedModel, add_ready_source, sse_events, use_model

from podcast_generation import data_store
from podcast_generation.agents.qa_chat import agent as qa_agent
from podcast_generation.agents.visual_specialists import utils as sandboxes
from podcast_generation.agents.visual_specialists.demo_creator import agent as demo_agent
from podcast_generation.agents.visual_specialists.demo_creator import tools as demo_tools
from podcast_generation.agents.visual_specialists.diagram_creator import tools as creator_tools
from podcast_generation.agents.visual_specialists.diagram_creator.render import svg_to_png
from podcast_generation.services import chat, db, figures, llm_usage

SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="80"><rect width="200" height="80" fill="#dbeafe"/>'
    '<text x="10" y="45" font-size="16">Input</text></svg>'
)


class NoVision(ScriptedModel):
    def _generate(self, *a, **k):
        raise AssertionError("the vision model was not scripted in this test")


@pytest.fixture(autouse=True)
def no_real_vision_model(monkeypatch):
    """Delivering a figure uses a second model. No test reaches the network for it unless it scripts one."""
    monkeypatch.setattr(chat, "build_vision_model", lambda: NoVision(script=[AIMessage(content="")]))


def use_vision(monkeypatch, *messages):
    model = ScriptedModel(script=list(messages))
    monkeypatch.setattr(chat, "build_vision_model", lambda: model)
    return model


@pytest.fixture()
def session(client):
    return client.post(nb_url(client, "chat/sessions")).json()


def new_figure(client, session, **kwargs):
    kwargs.setdefault("figure_id", db.new_id())
    figure, _ = figures.start_figure(session["id"], client.nb, kwargs.pop("title", "Flow"), kwargs.pop("brief", "A flow of three steps"), **kwargs)
    return figure


def finish(figure, status="done", **fields):
    """End a figure the way a run would, with an SVG in the data store when it is done."""
    if status == "done":
        data_store.write_text(f"diagrams/{figure['id']}.svg", SVG)
        fields.setdefault("content", f"diagrams/{figure['id']}.svg")
    db.update("figures", "id", figure["id"], status=status, stage="", **fields)
    return figures.get_figure(figure["id"])


# --- the table ----------------------------------------------------------------------------------

def test_a_figure_starts_running_and_the_same_tool_call_makes_only_one(client, session):
    first, created = figures.start_figure(session["id"], client.nb, "  Flow  of steps ", "Three steps", figure_id="abc")
    again, created_again = figures.start_figure(session["id"], client.nb, "Flow", "Three steps", figure_id="abc")
    assert (created, created_again) == (True, False)
    assert again["id"] == first["id"] and first["status"] == "running" and first["title"] == "Flow of steps"
    assert len(figures.list_figures(session["id"])) == 1


@pytest.mark.parametrize("brief", ["", "   ", "x" * (figures.MAX_BRIEF_CHARS + 1)])
def test_an_empty_or_overlong_brief_is_refused(client, session, brief):
    with pytest.raises(figures.FigureError):
        figures.start_figure(session["id"], client.nb, "T", brief, figure_id="abc")


def test_only_a_few_figures_are_drawn_at_once_per_chat(client, session):
    for _ in range(figures.MAX_RUNNING_PER_SESSION):
        new_figure(client, session)
    with pytest.raises(figures.FigureError) as refused:
        new_figure(client, session)
    assert refused.value.status_code == 409


def test_a_restart_fails_the_running_ones(client, session):
    running = new_figure(client, session)
    done = finish(new_figure(client, session))
    figures.recover_interrupted()
    assert figures.get_figure(running["id"])["status"] == "failed"
    assert "restart" in figures.get_figure(running["id"])["error"]
    assert figures.get_figure(done["id"])["status"] == "done"


def test_the_running_figures_are_named_in_a_prompt_note(client, session):
    assert figures.running_note(session["id"]) == ""
    new_figure(client, session, title="Habit loop")
    assert "Habit loop" in figures.running_note(session["id"])


# --- delivery -----------------------------------------------------------------------------------

def test_a_figure_is_claimed_for_delivery_once_and_only_when_it_has_ended(client, session):
    figure = new_figure(client, session)
    assert figures.claim_delivery(figure["id"]) is None  # still being drawn
    finish(figure)
    assert figures.claim_delivery(figure["id"])["id"] == figure["id"]
    assert figures.claim_delivery(figure["id"]) is None  # already claimed, as by another tab
    figures.release_delivery(figure["id"])
    assert figures.claim_delivery(figure["id"]) is not None  # a failed delivery can be tried again


def test_a_finished_figure_reaches_the_agent_as_a_message_with_its_picture(client, session):
    figure = finish(new_figure(client, session), notes="Three boxes in a row.")
    message = figures.delivery_message(figure)
    text, picture = message.content
    assert figures.is_delivery(message) and message.id == f"figure-{figure['id']}"
    assert "[figure ready]" in text["text"] and "Three boxes in a row." in text["text"] and "not from the user" in text["text"]
    assert picture["type"] == "image_url" and picture["image_url"]["url"].startswith("data:image/png;base64,")


def test_a_failed_figure_reaches_the_agent_as_text_with_the_reason(client, session):
    figure = finish(new_figure(client, session), status="failed", error="the sandbox is down")
    message = figures.delivery_message(figure)
    assert len(message.content) == 1
    assert "[figure failed]" in message.content[0]["text"] and "the sandbox is down" in message.content[0]["text"]
    assert "ready" not in message.content[0]["text"]  # no advice about a picture of a diagram that does not exist


def test_a_picture_that_cannot_be_rendered_still_delivers_the_text(client, session):
    figure = finish(new_figure(client, session), content="diagrams/missing.svg")
    message = figures.delivery_message(figure)
    assert len(message.content) == 1 and "could not be attached" in message.content[0]["text"]


def test_the_picture_is_shown_to_the_model_only_in_the_turn_that_delivers_it(client, session):
    delivery = figures.delivery_message(finish(new_figure(client, session)))
    messages = [delivery, AIMessage(content="Here it is."), HumanMessage("And the next question?")]
    shown = qa_agent._without_old_pictures(messages)
    assert isinstance(shown[0].content, str) and "[figure ready]" in shown[0].content  # the text stays and the picture is removed
    assert "no longer attached" in shown[0].content
    assert len(delivery.content) == 2  # the thread's own copy is untouched

    now = qa_agent._without_old_pictures([delivery])  # the delivery is the turn in progress
    assert now[0].content[-1]["type"] == "image_url"


# --- drawing ------------------------------------------------------------------------------------

class FakeSandbox:
    sandbox_id = "sbx-1"


class FakeCreator:
    """Replaces the diagram creator agent and replays the states of a run."""

    def __init__(self, states=None, error=None):
        self.states = states or []
        self.error = error

    def stream(self, state, config, stream_mode):
        assert stream_mode == "values" and state["sandboxId"] == "sbx-1" and config["configurable"]["thread_id"]
        yield {"messages": [HumanMessage("brief")]}
        if self.error:
            raise self.error
        yield from self.states


@pytest.fixture()
def creator(monkeypatch):
    from podcast_generation.agents.visual_specialists.diagram_creator import agent as creator_agent

    killed = []
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setattr(sandboxes, "create_sandbox", lambda thread_id, demo=False: FakeSandbox())
    monkeypatch.setattr(sandboxes, "kill_sandbox", killed.append)
    monkeypatch.setattr(creator_agent, "build_diagram_creator_model", lambda: None)
    creator_agent.killed = killed

    def use(fake):
        monkeypatch.setattr(creator_agent, "build_diagram_creator_agent", lambda model: fake)

    use.killed = killed
    return use


def ending(figure, svg=SVG, note="Three steps."):
    """The final state of a run that saved `svg` where the download tool would."""
    rel = f"diagrams/{figure['id']}.svg"
    data_store.write_text(rel, svg)
    return {"messages": [HumanMessage("brief"), AIMessage(content=note)], "local_svg_path": rel}


def test_a_drawn_figure_is_stored_and_its_sandbox_stopped(client, session, creator):
    figure = new_figure(client, session)
    creator(FakeCreator([ending(figure)]))
    figures.generate_figure(figure["id"])
    done = figures.get_figure(figure["id"])
    assert (done["status"], done["content"], done["notes"], done["error"]) == ("done", f"diagrams/{figure['id']}.svg", "Three steps.", "")
    assert figures.public(done)["url"] == f"/api/figures/{figure['id']}/file"
    assert creator.killed == ["sbx-1"]


def test_a_run_that_saves_nothing_fails(client, session, creator):
    figure = new_figure(client, session)
    creator(FakeCreator([{"messages": [AIMessage(content="I could not.")]}]))
    figures.generate_figure(figure["id"])
    failed = figures.get_figure(figure["id"])
    assert failed["status"] == "failed" and "did not save" in failed["error"]
    assert creator.killed == ["sbx-1"]


@pytest.mark.parametrize("svg", ['<svg xmlns="http://www.w3.org/2000/svg"><script>x()</script></svg>', "not xml at all"])
def test_an_invalid_svg_fails_even_when_the_creators_own_gate_gave_up(client, session, creator, svg):
    figure = new_figure(client, session)
    creator(FakeCreator([ending(figure, svg)]))
    figures.generate_figure(figure["id"])
    assert figures.get_figure(figure["id"])["status"] == "failed"


def test_a_crashing_run_is_recorded_on_the_row_and_never_raises(client, session, creator):
    figure = new_figure(client, session)
    creator(FakeCreator(error=RuntimeError("model down")))
    figures.generate_figure(figure["id"])
    failed = figures.get_figure(figure["id"])
    assert failed["status"] == "failed" and failed["error"] == "model down"
    assert creator.killed == ["sbx-1"]


def test_without_a_sandbox_key_the_figure_fails_with_the_reason(client, session, creator, monkeypatch):
    monkeypatch.delenv("E2B_API_KEY")
    figure = new_figure(client, session)
    figures.generate_figure(figure["id"])
    assert "E2B_API_KEY" in figures.get_figure(figure["id"])["error"]


def test_what_a_figure_costs_goes_to_its_chat(client, session, creator):
    figure = new_figure(client, session)

    class Costly(FakeCreator):
        def stream(self, state, config, stream_mode):
            llm_usage.charge_usage(type("R", (), {"usage": type("U", (), {"cost": 0.25})()})())
            yield from super().stream(state, config, stream_mode)

    creator(Costly([ending(figure)]))
    figures.generate_figure(figure["id"])
    assert db.one("SELECT llm_cost FROM sessions WHERE id = ?", [session["id"]])["llm_cost"] == pytest.approx(0.25)


# --- the diagram creator's own tools ------------------------------------------------------------

def test_the_render_helper_makes_a_png_and_refuses_what_is_not_an_svg():
    assert svg_to_png(SVG)[:4] == b"\x89PNG"
    with pytest.raises(ValueError):  # resvg refuses markup that is not an SVG
        svg_to_png("<not-an-svg/>")


@pytest.mark.parametrize("code, fragment", [("<svg", "well-formed"), ("<html xmlns='x'/>", "root element")])
def test_write_svg_refuses_a_document_that_is_not_an_svg(code, fragment):
    assert fragment in creator_tools._not_an_svg(code)
    assert creator_tools._not_an_svg(SVG) is None


@pytest.mark.parametrize("body", ['<rect onclick="x()"/>', '<g OnMouseOver="x()"/>', '<animate onbegin="x()"/>'])
def test_the_gate_refuses_event_handlers(body):
    from podcast_generation.agents.visual_specialists.diagram_creator.agent import final_svg_gate

    ns = 'xmlns="http://www.w3.org/2000/svg"'
    assert "event handler" in final_svg_gate(f"<svg {ns}>{body}</svg>")
    assert "event handler" in final_svg_gate(f'<svg {ns} onload="x()"/>')
    assert final_svg_gate(SVG) is None


def test_a_tool_never_starts_a_sandbox_of_its_own(monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setattr(sandboxes, "create_sandbox", lambda *a, **k: pytest.fail("a tool started a sandbox"))
    runtime = type("Runtime", (), {"state": {}, "tool_call_id": "c1"})()
    with pytest.raises(RuntimeError, match="sandboxId"):
        creator_tools.DiagramCreatorTools.write_svg.func(code=SVG, path="/home/user/d.svg", runtime=runtime)


# --- the chat agent's tool ----------------------------------------------------------------------

DIAGRAM_CALL = AIMessage(content="", tool_calls=[{
    "name": "make_diagram", "args": {"title": "Deep work loop", "brief": "A loop: focus, rest, focus."}, "id": "call_d1",
}])


def ask(client, session, text="Draw the deep work loop"):
    return client.post(f"/api/chat/sessions/{session['id']}/messages", json={"message": text, "source_slugs": ["deep_work"]})


def test_the_chat_agent_starts_a_diagram_and_answers_without_waiting(client, session, monkeypatch):
    add_ready_source(client, monkeypatch)
    use_model(monkeypatch, DIAGRAM_CALL, AIMessage(content="The book describes a loop. The diagram is being drawn."))
    monkeypatch.setenv("E2B_API_KEY", "test")
    launched = []
    monkeypatch.setattr(figures, "launch", launched.append)

    events = sse_events(ask(client, session))

    assert events[-1]["type"] == "done"
    assert {"type": "status", "text": "Starting the diagram…"} in events
    [row] = figures.list_figures(session["id"])
    assert (row["title"], row["prompt"], row["status"], row["notebook_id"]) == ("Deep work loop", "A loop: focus, rest, focus.", "running", client.nb)
    assert launched == [row["id"]]
    listed = client.get(f"/api/chat/sessions/{session['id']}/figures").json()
    assert [(f["id"], f["status"], f["delivered"], f["url"]) for f in listed] == [(row["id"], "running", False, None)]


def test_asking_twice_for_the_same_tool_call_draws_one_diagram(client, session, monkeypatch):
    add_ready_source(client, monkeypatch)
    use_model(monkeypatch, DIAGRAM_CALL, AIMessage(content="Drawing."))
    monkeypatch.setenv("E2B_API_KEY", "test")
    launched = []
    monkeypatch.setattr(figures, "launch", launched.append)
    ask(client, session)
    # run the same tool call again, with the same session and call id
    from podcast_generation.agents.qa_chat.tools import QAChatAgentTools

    class Runtime:
        config = {"configurable": {"session_id": session["id"], "notebook_id": client.nb}}
        tool_call_id = "call_d1"

    QAChatAgentTools.make_diagram.func(title="Deep work loop", brief="A loop.", runtime=Runtime())
    assert len(figures.list_figures(session["id"])) == 1 and len(launched) == 1


def test_without_a_sandbox_key_the_agent_is_told_diagrams_are_unavailable(client, session, monkeypatch):
    add_ready_source(client, monkeypatch)
    use_model(monkeypatch, DIAGRAM_CALL, AIMessage(content="Sorry, no diagrams here."))
    monkeypatch.delenv("E2B_API_KEY", raising=False)
    assert sse_events(ask(client, session))[-1]["type"] == "done"
    assert figures.list_figures(session["id"]) == []


# --- delivery through the API -------------------------------------------------------------------

def deliver(client, session, figure, slugs=("deep_work",)):
    return client.post(
        f"/api/chat/sessions/{session['id']}/figures/{figure['id']}/deliver", json={"source_slugs": list(slugs)},
    )


def test_a_finished_figure_is_delivered_and_the_agent_tells_the_user(client, session, monkeypatch):
    add_ready_source(client, monkeypatch)
    figure = finish(new_figure(client, session))
    use_model(monkeypatch, AIMessage(content="not this one"))
    vision = use_vision(monkeypatch, AIMessage(content="The diagram is ready: it shows one input box."))

    events = sse_events(deliver(client, session, figure))

    kinds = [e["type"] for e in events]
    assert kinds[0] == "figure" and kinds[-1] == "done" and "error" not in kinds
    assert events[0]["figure"]["id"] == figure["id"] and events[0]["figure"]["url"]
    assert vision.calls == 1  # the picture went to the vision model
    assert "".join(e["text"] for e in events if e["type"] == "token") == "The diagram is ready: it shows one input box."

    history = client.get(f"/api/chat/sessions/{session['id']}/messages").json()
    assert [m["role"] for m in history] == ["assistant"]  # the app's message is not a user bubble
    assert [f["id"] for f in history[0]["figures"]] == [figure["id"]]
    assert history[0]["figures"][0]["delivered"] is True


def test_delivering_twice_tells_the_user_once(client, session, monkeypatch):
    add_ready_source(client, monkeypatch)
    figure = finish(new_figure(client, session))
    use_model(monkeypatch, AIMessage(content="Ready."))
    use_vision(monkeypatch, AIMessage(content="Ready."))
    deliver(client, session, figure)
    again = sse_events(deliver(client, session, figure))
    assert [e["type"] for e in again] == ["done"]
    assert len(client.get(f"/api/chat/sessions/{session['id']}/messages").json()) == 1


def test_a_figure_still_being_drawn_is_not_delivered(client, session, monkeypatch):
    add_ready_source(client, monkeypatch)
    figure = new_figure(client, session)
    use_model(monkeypatch, AIMessage(content="Never said."))
    assert [e["type"] for e in sse_events(deliver(client, session, figure))] == ["done"]
    assert client.get(f"/api/chat/sessions/{session['id']}/messages").json() == []


def test_a_failed_figure_is_delivered_too_so_the_user_is_told(client, session, monkeypatch):
    add_ready_source(client, monkeypatch)
    figure = finish(new_figure(client, session), status="failed", error="the sandbox is down")
    use_model(monkeypatch, AIMessage(content="The diagram could not be drawn. Shall I try again?"))  # there is no picture, so the chat model answers
    events = sse_events(deliver(client, session, figure))
    assert events[0]["figure"]["status"] == "failed" and events[-1]["type"] == "done"
    history = client.get(f"/api/chat/sessions/{session['id']}/messages").json()
    assert history[0]["figures"][0]["status"] == "failed"


def test_a_delivery_that_fails_can_be_tried_again(client, session, monkeypatch):
    add_ready_source(client, monkeypatch)
    figure = finish(new_figure(client, session))

    class Broken(ScriptedModel):
        def _generate(self, *a, **k):
            raise RuntimeError("model down")

    use_model(monkeypatch, AIMessage(content="unused"))
    monkeypatch.setattr(chat, "build_vision_model", lambda: Broken(script=[AIMessage(content="x")]))
    events = sse_events(deliver(client, session, figure))
    assert events[-1]["type"] == "error"
    assert figures.get_figure(figure["id"])["delivered_at"] is None  # released, so it can be delivered again
    assert figures.public(figures.get_figure(figure["id"]))["delivered"] is False


def test_the_agent_can_be_delivered_to_with_no_source_selected(client, session, monkeypatch):
    add_ready_source(client, monkeypatch)
    figure = finish(new_figure(client, session))
    use_model(monkeypatch, AIMessage(content="Ready."))
    use_vision(monkeypatch, AIMessage(content="Ready."))
    assert sse_events(deliver(client, session, figure, slugs=()))[-1]["type"] == "done"


def test_a_figure_of_another_chat_cannot_be_delivered(client, session, monkeypatch):
    other = client.post(nb_url(client, "chat/sessions")).json()
    figure = finish(new_figure(client, other))
    assert deliver(client, session, figure).status_code == 404
    assert client.post(f"/api/chat/sessions/{session['id']}/figures/nope/deliver", json={}).status_code == 404


def test_the_delivery_turn_is_checked_as_text_without_the_apps_message(client, session, monkeypatch):
    from podcast_generation.agents.qa_chat import guardrail

    add_ready_source(client, monkeypatch)
    judged = []
    verdicts = iter([0.1, 0.95])  # reject the first reply, accept the rewrite
    monkeypatch.setattr(guardrail, "_grounded_probability", lambda j: judged.append(j) or next(verdicts))
    figure = finish(new_figure(client, session))
    use_model(monkeypatch, AIMessage(content="unused"))
    use_vision(monkeypatch, AIMessage(content="Rest doubles output."), AIMessage(content="The diagram is ready."))
    events = sse_events(deliver(client, session, figure))
    assert events[-1]["type"] == "done"
    assert "".join(e["text"] for e in events if e["type"] == "token") == "The diagram is ready."
    assert [j["answer"] for j in judged] == ["Rest doubles output.", "The diagram is ready."]
    assert all(set(j) == {"answer", "findings"} for j in judged)  # no picture and no app message


def test_a_delivery_cancelled_by_a_disconnect_is_released(client, session, monkeypatch):
    figure = finish(new_figure(client, session))
    engine = chat.ChatEngine()

    async def main():
        with anyio.CancelScope() as scope:  # the web server cancels a request like this when the client disconnects

            async def turn(*args, **kwargs):
                scope.cancel()
                await anyio.sleep(1)
                yield {"type": "done"}

            monkeypatch.setattr(engine, "_turn", turn)
            async for _ in engine.stream_figure(session["id"], figure["id"], [], client.nb):
                pass
        assert figures.get_figure(figure["id"])["delivered_at"] is None  # released before the cancellation moved on

    anyio.run(main)


# --- serving the file ---------------------------------------------------------------------------

def test_the_svg_is_served_where_scripts_cannot_run(client, session):
    figure = finish(new_figure(client, session))
    response = client.get(f"/api/figures/{figure['id']}/file")
    assert response.status_code == 200 and response.headers["content-type"] == "image/svg+xml"
    assert "sandbox" in response.headers["content-security-policy"] and "default-src 'none'" in response.headers["content-security-policy"]
    assert b"<svg" in response.content


def test_a_figure_without_a_file_is_404(client, session):
    assert client.get(f"/api/figures/{new_figure(client, session)['id']}/file").status_code == 404
    assert client.get("/api/figures/nope/file").status_code == 404


def test_listing_the_figures_of_an_unknown_chat_is_404(client):
    assert client.get("/api/chat/sessions/nope/figures").status_code == 404


# --- removing -----------------------------------------------------------------------------------

def test_deleting_a_chat_removes_its_figures_and_files(client, session):
    figure = finish(new_figure(client, session))
    assert data_store.exists(figure["content"])
    assert client.delete(f"/api/chat/sessions/{session['id']}").status_code == 204
    assert figures.get_figure(figure["id"]) is None and not data_store.exists(figure["content"])


def test_a_notebook_with_a_figure_being_drawn_cannot_be_deleted(client, session):
    new_figure(client, session)
    assert client.delete(f"/api/notebooks/{client.nb}").status_code == 409


def test_deleting_a_notebook_removes_its_figures(client, session):
    figure = finish(new_figure(client, session))
    assert client.delete(f"/api/notebooks/{client.nb}").status_code == 204
    assert figures.get_figure(figure["id"]) is None and not data_store.exists(figure["content"])


def test_a_question_after_a_delivery_goes_to_the_chat_model_without_the_picture(client, session, monkeypatch):
    seen = []

    class Recorder(ScriptedModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            seen.append(messages)
            return super()._generate(messages, stop, run_manager, **kwargs)

    add_ready_source(client, monkeypatch)
    figure = finish(new_figure(client, session))
    use_model(monkeypatch, AIMessage(content="unused"))
    monkeypatch.setattr(chat, "build_chat_model", lambda: Recorder(script=[AIMessage(content="A plain answer.")]))
    vision = use_vision(monkeypatch, AIMessage(content="Ready."))

    deliver(client, session, figure)
    assert sse_events(ask(client, session, "Thanks. What else is there?"))[-1]["type"] == "done"

    assert vision.calls == 1 and len(seen) == 1  # the follow-up question never reached the vision model
    assert not any(isinstance(m.content, list) and any(b.get("type") == "image_url" for b in m.content) for m in seen[0])
    assert any("no longer attached" in str(m.content) for m in seen[0])


# --- demos --------------------------------------------------------------------------------------

HTML = "<!DOCTYPE html><html><head><title>Loop</title></head><body><button>Next</button></body></html>"


def new_demo(client, session, **kwargs):
    return new_figure(client, session, kind=figures.KIND_DEMO, title=kwargs.pop("title", "Loop demo"), **kwargs)


def finish_demo(figure, **fields):
    data_store.write_text(f"demos/{figure['id']}.html", HTML)
    db.update("figures", "id", figure["id"], status="done", stage="", content=f"demos/{figure['id']}.html", **fields)
    return figures.get_figure(figure["id"])


@pytest.fixture()
def demo_creator(monkeypatch):
    """Replaces the demo creator, its sandbox and the render check. `checks` collects the runs of the check."""
    started, killed, checks = [], [], []
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setattr(sandboxes, "create_sandbox", lambda thread_id, demo=False: started.append(demo) or FakeSandbox())
    monkeypatch.setattr(sandboxes, "kill_sandbox", killed.append)
    monkeypatch.setattr(demo_agent, "build_demo_creator_model", lambda: None)
    monkeypatch.setattr(demo_tools, "read_demo", lambda sandbox, path: HTML)

    def use(fake, check=(True, "no errors")):
        monkeypatch.setattr(demo_agent, "build_demo_creator_agent", lambda model: fake)
        monkeypatch.setattr(demo_tools, "run_demo_check", lambda sandbox, path: checks.append(path) or check)

    use.started, use.killed, use.checks = started, killed, checks
    return use


def built(passed=True, note="Press Next to step through the loop."):
    """The final state of a run that wrote a demo, which has passed the check or not."""
    return {
        "messages": [HumanMessage("brief"), AIMessage(content=note)], "html_path": "/home/user/demo.html",
        "passed_sha": demo_tools.sha(HTML) if passed else "",
    }


def test_a_built_demo_is_stored_and_its_sandbox_stopped(client, session, demo_creator):
    figure = new_demo(client, session)
    demo_creator(FakeCreator([built()]))
    figures.generate_figure(figure["id"])
    done = figures.get_figure(figure["id"])
    assert (done["status"], done["content"], done["error"]) == ("done", f"demos/{figure['id']}.html", "")
    assert done["notes"] == "Press Next to step through the loop."
    assert data_store.read_text(done["content"]) == HTML
    assert (demo_creator.started, demo_creator.killed) == ([True], ["sbx-1"])  # the sandbox with the browser
    assert demo_creator.checks == []  # this version had already passed in the run


def test_a_demo_that_never_passed_is_checked_again_and_kept_only_if_it_passes(client, session, demo_creator):
    good, bad = new_demo(client, session), new_demo(client, session)
    demo_creator(FakeCreator([built(passed=False)]))
    figures.generate_figure(good["id"])
    demo_creator(FakeCreator([built(passed=False)]), check=(False, "uncaught errors: x is not defined"))
    figures.generate_figure(bad["id"])
    assert figures.get_figure(good["id"])["status"] == "done"
    failed = figures.get_figure(bad["id"])
    assert failed["status"] == "failed" and "x is not defined" in failed["error"] and failed["content"] == ""
    assert not data_store.exists(f"demos/{bad['id']}.html")
    assert len(demo_creator.checks) == 2 and demo_creator.killed == ["sbx-1", "sbx-1"]


@pytest.mark.parametrize("run, reason", [
    (FakeCreator([{"messages": [AIMessage(content="I could not.")]}]), "did not write"),
    (FakeCreator(error=RuntimeError("model down")), "model down"),
])
def test_a_demo_run_without_a_demo_fails_and_still_stops_the_sandbox(client, session, demo_creator, run, reason):
    figure = new_demo(client, session)
    demo_creator(run)
    figures.generate_figure(figure["id"])
    failed = figures.get_figure(figure["id"])
    assert failed["status"] == "failed" and reason in failed["error"]
    assert demo_creator.killed == ["sbx-1"]


def test_the_stage_follows_what_the_demo_creator_is_doing():
    calling = AIMessage(content="", tool_calls=[{"name": "run_demo", "args": {}, "id": "c"}])
    assert figures._stage_of({"messages": [calling]}, "Writing the demo") == "Testing the demo"
    assert figures._stage_of({"messages": [HumanMessage("brief")]}, "Writing the demo") == "Writing the demo"


def test_a_demo_reaches_the_agent_as_text_with_the_creators_note(client, session):
    done = figures.delivery_message(finish_demo(new_demo(client, session), notes="Press Next."))
    [text] = done.content
    assert "[demo ready]" in text["text"] and "Press Next." in text["text"] and "not from the user" in text["text"]
    failed = figures.delivery_message(finish(new_demo(client, session), status="failed", error="no browser"))
    assert "[demo failed]" in failed.content[0]["text"] and "no browser" in failed.content[0]["text"]
    # in later turns it is left as it is: there was never a picture to take out
    assert qa_agent._without_old_pictures([done, HumanMessage("next")])[0] is done


def test_a_running_demo_is_named_as_one_in_the_prompt_note(client, session):
    new_demo(client, session, title="Habit loop")
    assert 'interactive demo "Habit loop"' in figures.running_note(session["id"])


DEMO_CALL = AIMessage(content="", tool_calls=[{
    "name": "make_demo", "args": {"title": "Deep work loop", "brief": "Step through: focus, rest."}, "id": "call_m1",
}])


def test_the_chat_agent_starts_a_demo_and_answers_without_waiting(client, session, monkeypatch):
    add_ready_source(client, monkeypatch)
    use_model(monkeypatch, DEMO_CALL, AIMessage(content="The book describes a loop. The demo is being built."))
    monkeypatch.setenv("E2B_API_KEY", "test")
    launched = []
    monkeypatch.setattr(figures, "launch", launched.append)

    events = sse_events(ask(client, session, "Make a demo of the loop"))

    assert events[-1]["type"] == "done" and {"type": "status", "text": "Starting the demo…"} in events
    [row] = figures.list_figures(session["id"])
    assert (row["kind"], row["title"], row["status"]) == ("html", "Deep work loop", "running")
    assert launched == [row["id"]]


def test_a_finished_demo_is_delivered_by_the_chat_model(client, session, monkeypatch):
    add_ready_source(client, monkeypatch)
    figure = finish_demo(new_demo(client, session), notes="Press Next.")
    use_model(monkeypatch, AIMessage(content="The demo is ready: press Next to step through it."))  # no picture to look at
    events = sse_events(deliver(client, session, figure))
    assert events[0]["figure"]["kind"] == "html" and events[-1]["type"] == "done"
    assert "".join(e["text"] for e in events if e["type"] == "token").startswith("The demo is ready")


def test_a_demo_is_served_as_a_page_that_runs_but_cannot_reach_the_app(client, session):
    figure = finish_demo(new_demo(client, session))
    response = client.get(f"/api/figures/{figure['id']}/file")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/html")
    policy = response.headers["content-security-policy"]
    assert "sandbox allow-scripts" in policy and "allow-same-origin" not in policy and "default-src 'none'" in policy
    assert response.text == HTML


def test_deleting_a_chat_removes_its_demos(client, session):
    figure = finish_demo(new_demo(client, session))
    assert client.delete(f"/api/chat/sessions/{session['id']}").status_code == 204
    assert not data_store.exists(figure["content"])


# --- the demo creator's own tools ---------------------------------------------------------------

def test_write_demo_refuses_what_is_not_a_complete_html_page():
    assert demo_tools._not_an_html(HTML) is None
    assert demo_tools._not_an_html("<div>no doctype</div>")


@pytest.fixture()
def checked(monkeypatch):
    """The render check with a fake sandbox. `use(passed)` sets its verdict, and `checked.runs` counts the runs."""
    runs = []
    monkeypatch.setattr(demo_tools, "_connect_sandbox", lambda sandbox_id, refresh=False: FakeSandbox())
    monkeypatch.setattr(demo_tools, "read_demo", lambda sandbox, path: HTML)

    def use(passed):
        monkeypatch.setattr(demo_tools, "run_demo_check", lambda sandbox, path: runs.append(path) or (passed, "report"))

    use.runs = runs
    return use


def guard(**state):
    return demo_agent.output_guardrail.after_agent({"html_path": "/d.html", "sandboxId": "sbx-1", **state}, None)


def test_the_demo_guardrail_accepts_a_passing_demo_without_running_it_twice(checked):
    checked(True)
    assert guard() == {"passed_sha": demo_tools.sha(HTML)}
    assert guard(passed_sha=demo_tools.sha(HTML)) == {"passed_sha": demo_tools.sha(HTML)}
    assert len(checked.runs) == 1


def test_the_demo_guardrail_sends_a_failing_demo_back_a_few_times(checked):
    checked(False)
    again = guard(gate_attempts=0)
    assert again["jump_to"] == "model" and again["gate_attempts"] == 1
    assert "jump_to" not in guard(gate_attempts=demo_agent.MAX_GATE_ATTEMPTS)  # gives up, and the service rejects the demo
    assert demo_agent.output_guardrail.after_agent({"sandboxId": "sbx-1"}, None) is None  # nothing was written
