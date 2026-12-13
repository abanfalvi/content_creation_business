"""The grounding guardrail: after the QA agent answers, a decision model checks the answer against the findings.

Unit tests drive the middleware hook directly with a stubbed judge; the client tests run a whole
chat turn with a scripted model and a scripted judge.
"""

from conftest import nb_url
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, ToolMessage
from test_chat import ANSWER, TOOL_CALL, add_ready_source, ask, use_model

from podcast_generation.agents.qa_chat import guardrail
from podcast_generation.agents.qa_chat.guardrail import (
    FEEDBACK_PREFIX,
    MAX_GROUNDING_ATTEMPTS,
    _findings,
    _last_answer,
    _render_findings,
    _turn_attempts,
    check_grounding,
    is_feedback,
)


def hit(ref, text="passage text", kind="chunk"):
    return {"ref": ref, "kind": kind, "slug": "book", "title": "Book", "chapter": "Ch 1", "text": text}


def tool_msg(*refs):
    return ToolMessage("results", tool_call_id="t1", artifact=[hit(r) for r in refs])


def run_hook(messages):
    return check_grounding.after_agent({"messages": messages}, None)


# --- message helpers -----------------------------------------------------------------------

def test_findings_collect_every_tool_artifact_in_the_thread_deduped_by_ref():
    messages = [
        HumanMessage("q1"),
        tool_msg("r1", "r2"),
        AIMessage("answer"),
        HumanMessage("q2"),
        tool_msg("r2", "r3"),
    ]
    assert [h["ref"] for h in _findings(messages)] == ["r1", "r2", "r3"]
    assert _findings([HumanMessage("q")]) == []


def test_render_findings_marks_each_passage_with_its_ref_and_summary_kind():
    text = _render_findings([hit("a-1", "chunk text"), hit("a-2s", "recap", kind="summary")])
    assert "[[a-1]] Book — Ch 1\nchunk text" in text
    assert "[[a-2s]] Book — Ch 1 (summary)\nrecap" in text


def test_render_findings_leaves_out_the_oldest_passages_when_over_the_limit(monkeypatch):
    monkeypatch.setattr(guardrail, "MAX_JUDGE_CHARS", 250)
    text = _render_findings([hit(r, "x" * 80) for r in ("old", "middle", "new")])  # about 100 characters each
    assert "[[old]]" not in text
    assert text.index("[[middle]]") < text.index("[[new]]")
    assert len(text) <= 250

    alone = _render_findings([hit("old"), hit("huge", "x" * 500)])  # the newest is kept, cut to the limit
    assert alone.startswith("[[huge]]") and len(alone) == 250


def test_render_findings_keeps_the_cited_passages_when_over_the_limit(monkeypatch):
    monkeypatch.setattr(guardrail, "MAX_JUDGE_CHARS", 250)
    hits = [hit(r, "x" * 80) for r in ("old", "middle", "new")]  # room for two
    text = _render_findings(hits, guardrail.cited_refs("As the book says [[old]]."))
    assert "[[middle]]" not in text
    assert text.index("[[old]]") < text.index("[[new]]")


def test_last_answer_is_the_last_ai_message_that_is_not_a_tool_call():
    messages = [HumanMessage("q"), AIMessage("", tool_calls=[{"name": "t", "args": {}, "id": "1"}]),
                tool_msg("r1"), AIMessage("the answer")]
    assert _last_answer(messages).content == "the answer"
    assert _last_answer([HumanMessage("q"), AIMessage("", tool_calls=[{"name": "t", "args": {}, "id": "1"}])]) is None


def test_turn_attempts_counts_only_feedback_after_the_last_user_message():
    feedback = HumanMessage(f"{FEEDBACK_PREFIX} fix it")
    messages = [HumanMessage("q1"), feedback, AIMessage("a1"), HumanMessage("q2"), feedback, feedback, AIMessage("a2")]
    assert _turn_attempts(messages) == 2
    assert _turn_attempts([HumanMessage("q"), AIMessage("a")]) == 0
    assert is_feedback(feedback) and not is_feedback(HumanMessage("hello"))


# --- the hook with a stubbed judge -----------------------------------------------------------

def judged_messages(answer="An answer [[r1]]."):
    return [HumanMessage("How do I focus?"), tool_msg("r1"), AIMessage(answer, id="ai1")]


def test_a_grounded_answer_is_accepted_and_the_judge_sees_the_answer_and_findings(monkeypatch):
    seen = []
    monkeypatch.setattr(guardrail, "_grounded_probability", lambda judged: seen.append(judged) or 0.95)
    assert run_hook(judged_messages()) is None
    (judged,) = seen
    assert judged["question"] == "How do I focus?"
    assert judged["answer"] == "An answer [[r1]]."
    assert "[[r1]]" in judged["findings"] and "passage text" in judged["findings"]


def test_an_ungrounded_answer_is_sent_back_to_the_model_with_the_rejected_one_removed(monkeypatch):
    monkeypatch.setattr(guardrail, "_grounded_probability", lambda judged: 0.1)
    result = run_hook(judged_messages())
    assert result["jump_to"] == "model"
    removal = next(m for m in result["messages"] if isinstance(m, RemoveMessage))
    feedback = next(m for m in result["messages"] if isinstance(m, HumanMessage))
    assert removal.id == "ai1"
    assert str(feedback.content).startswith(FEEDBACK_PREFIX) and "P(grounded)=0.10" in str(feedback.content)


def test_after_max_attempts_the_answer_ships_even_when_ungrounded(monkeypatch):
    monkeypatch.setattr(guardrail, "_grounded_probability", lambda judged: 0.1)
    messages = [HumanMessage("q"), tool_msg("r1")]
    for i in range(MAX_GROUNDING_ATTEMPTS + 1):
        messages.append(AIMessage(f"answer {i}", id=f"ai{i}"))
        result = run_hook(messages)
        if i < MAX_GROUNDING_ATTEMPTS:
            assert result is not None and result["jump_to"] == "model"
            messages.extend(result["messages"])  # the send-back lands in the thread, like the graph applies it
        else:
            assert result is None  # out of retries


def test_without_findings_the_judge_still_runs_and_is_told_nothing_was_retrieved(monkeypatch):
    seen = []
    monkeypatch.setattr(guardrail, "_grounded_probability", lambda judged: seen.append(judged) or 0.95)
    assert run_hook([HumanMessage("hi"), AIMessage("Hello!")]) is None  # small talk: grounded
    (judged,) = seen
    assert "No passages were retrieved" in judged["findings"]


def test_a_made_up_answer_without_any_tool_call_is_sent_back_with_search_instructions(monkeypatch):
    monkeypatch.setattr(guardrail, "_grounded_probability", lambda judged: 0.1)
    messages = [HumanMessage("What does the book say about focus?"), AIMessage("Focus is a myth [[r1]].", id="ai1")]
    result = run_hook(messages)
    assert result["jump_to"] == "model"
    feedback = next(m for m in result["messages"] if isinstance(m, HumanMessage))
    assert "without retrieving anything" in str(feedback.content)
    assert "search them first" in str(feedback.content)


def test_a_judge_outage_fails_open(monkeypatch):
    monkeypatch.setattr(guardrail, "_grounded_probability", lambda judged: None)
    assert run_hook(judged_messages()) is None


def test_no_answer_yet_returns_none(monkeypatch):
    monkeypatch.setattr(guardrail, "_grounded_probability", lambda judged: 0.1)
    assert run_hook([HumanMessage("q"), AIMessage("", tool_calls=[{"name": "t", "args": {}, "id": "1"}])]) is None


# --- whole chat turns -------------------------------------------------------------------------

def stub_judge(monkeypatch, scores):
    it = iter(scores)
    monkeypatch.setattr(guardrail, "_grounded_probability", lambda judged: next(it))


def test_an_ungrounded_answer_is_never_streamed_and_only_the_corrected_one_is(client, monkeypatch):
    add_ready_source(client, monkeypatch)
    bad = AIMessage(content="Focus is a myth [[r1]].")
    good = AIMessage(content="Work without distraction [[r1]].")
    use_model(monkeypatch, TOOL_CALL, bad, good)
    stub_judge(monkeypatch, [0.1, 0.95])
    session = client.post(nb_url(client, "chat/sessions")).json()

    events = ask(client, session, "How do I focus?")
    assert events[-1]["type"] == "done" and "error" not in [e["type"] for e in events]
    streamed = "".join(e["text"] for e in events if e["type"] == "token")
    assert streamed == good.content          # only the answer that passed the guardrail was streamed…
    assert bad.content not in streamed       # …the rejected one never reached the client
    assert "restart" not in [e["type"] for e in events]

    history = client.get(f"/api/chat/sessions/{session['id']}/messages").json()
    assert [m["role"] for m in history] == ["user", "assistant"]   # the rejected answer is gone, the feedback too
    assert history[1]["text"] == good.content
    assert [s["ref"] for s in history[1]["sources"]] == ["r1"]


def test_a_grounded_answer_passes_without_a_restart(client, monkeypatch):
    add_ready_source(client, monkeypatch)
    use_model(monkeypatch, TOOL_CALL, ANSWER)
    stub_judge(monkeypatch, [0.9])
    session = client.post(nb_url(client, "chat/sessions")).json()

    events = ask(client, session, "How do I focus?")
    assert events[-1]["type"] == "done"
    assert "restart" not in [e["type"] for e in events]
    assert "".join(e["text"] for e in events if e["type"] == "token") == ANSWER.content


def test_after_max_send_backs_the_last_answer_ships_anyway(client, monkeypatch):
    add_ready_source(client, monkeypatch)
    answers = [AIMessage(content=f"Wrong {i} [[r1]].") for i in range(MAX_GROUNDING_ATTEMPTS + 1)]
    use_model(monkeypatch, TOOL_CALL, *answers)
    stub_judge(monkeypatch, [0.1] * (MAX_GROUNDING_ATTEMPTS + 1))
    session = client.post(nb_url(client, "chat/sessions")).json()

    events = ask(client, session, "How do I focus?")
    assert events[-1]["type"] == "done"
    assert "restart" not in [e["type"] for e in events]
    assert "".join(e["text"] for e in events if e["type"] == "token") == answers[-1].content  # only the last one streamed

    history = client.get(f"/api/chat/sessions/{session['id']}/messages").json()
    assert [m["role"] for m in history] == ["user", "assistant"]
    assert history[1]["text"] == answers[-1].content


def test_an_answer_made_up_without_any_tool_call_is_sent_back_to_search_first(client, monkeypatch):
    add_ready_source(client, monkeypatch)
    made_up = AIMessage(content="The book says focus is a myth.")
    searched = use_model(monkeypatch, made_up, TOOL_CALL, ANSWER)
    stub_judge(monkeypatch, [0.1, 0.95])
    session = client.post(nb_url(client, "chat/sessions")).json()

    events = ask(client, session, "How do I focus?")
    assert events[-1]["type"] == "done"
    assert "restart" not in [e["type"] for e in events]
    assert "".join(e["text"] for e in events if e["type"] == "token") == ANSWER.content
    assert made_up.content not in "".join(e.get("text", "") for e in events)  # the made-up answer never streamed
    assert searched == [(["deep_work"], "focus")]  # after the send-back the model actually searched

    history = client.get(f"/api/chat/sessions/{session['id']}/messages").json()
    assert [m["role"] for m in history] == ["user", "assistant"]
    assert history[1]["text"] == ANSWER.content
    assert [s["ref"] for s in history[1]["sources"]] == ["r1"]


def test_a_judge_outage_fails_open_in_a_whole_turn(client, monkeypatch):
    add_ready_source(client, monkeypatch)
    use_model(monkeypatch, TOOL_CALL, ANSWER)
    monkeypatch.setattr(guardrail, "_grounded_probability", lambda judged: None)
    session = client.post(nb_url(client, "chat/sessions")).json()

    events = ask(client, session, "How do I focus?")
    assert events[-1]["type"] == "done"
    assert "restart" not in [e["type"] for e in events]
    assert "".join(e["text"] for e in events if e["type"] == "token") == ANSWER.content
