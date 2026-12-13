"""The brief: what a model's reply is turned into before the picture is designed from it."""
import json

import pytest

from podcast_generation.agents.visual_specialists.infographic_workflow import brief as brief_mod
from podcast_generation.agents.visual_specialists.infographic_workflow import infographic_gen
from podcast_generation.agents.visual_specialists.infographic_workflow.brief import parse_brief


def reply(**over):
    data = {"title": "Focus Wins", "summary": "Depth beats hours.",
            "sections": [{"label": "Deep hours", "value": "4 a day", "detail": "A ceiling."}], **over}
    return json.dumps(data)


def test_a_plain_reply_is_read():
    assert parse_brief(reply()) == {
        "title": "Focus Wins", "summary": "Depth beats hours.",
        "sections": [{"label": "Deep hours", "value": "4 a day", "detail": "A ceiling."}]}


def test_a_fence_or_a_sentence_around_the_json_is_tolerated():
    assert parse_brief("Here you go:\n```json\n" + reply() + "\n```\nDone.")["title"] == "Focus Wins"
    assert parse_brief("Sure! " + reply() + " Hope it helps")["title"] == "Focus Wins"


def test_what_is_drawn_is_capped():
    long = "x" * 500
    sections = [{"label": long, "value": long, "detail": long}] * 20
    brief = parse_brief(reply(sections=sections, title=long, summary=long))
    assert len(brief["sections"]) == brief_mod.MAX_SECTIONS
    section = brief["sections"][0]
    assert len(section["label"]) == brief_mod.MAX_LABEL_CHARS and len(section["value"]) == brief_mod.MAX_VALUE_CHARS
    assert len(section["detail"]) == brief_mod.MAX_DETAIL_CHARS
    assert len(brief["title"]) == brief_mod.MAX_TITLE_CHARS and len(brief["summary"]) == brief_mod.MAX_SUMMARY_CHARS


def test_a_section_with_nothing_to_draw_is_dropped_not_padded():
    sections = [{"label": "", "value": "7"}, {"label": "No value", "value": " "}, "text", None,
                {"label": "Kept", "value": "9"}]
    assert parse_brief(reply(sections=sections))["sections"] == [{"label": "Kept", "value": "9", "detail": ""}]


def test_whitespace_and_non_text_values_are_normalised():
    section = {"label": "A  \n b", "value": 42, "detail": None}
    assert parse_brief(reply(sections=[section]))["sections"] == [{"label": "A b", "value": "42", "detail": ""}]


@pytest.mark.parametrize("raw", ["", "no json here", "[1, 2]", "{broken", reply(sections=[]), reply(sections="many"),
                                 reply(sections=[{"label": "", "value": ""}])])
def test_a_reply_without_a_usable_brief_is_refused(raw):
    with pytest.raises(ValueError):
        parse_brief(raw)


def test_the_brief_writer_prompt_states_the_caps_the_code_enforces():
    prompt = infographic_gen.BRIEF_SYSTEM_PROMPT
    assert f"at most {brief_mod.MAX_SECTIONS}" in prompt and f"under {brief_mod.MAX_LABEL_CHARS}" in prompt
    assert "$" not in prompt


def test_the_prompt_writer_designs_from_the_brief_alone():
    assert "Brief:" in infographic_gen._enhancer_input("focus", "9:16", {"title": "T", "summary": "S", "sections": []})
    assert "Source context" not in infographic_gen.ENHANCER_SYSTEM_PROMPT


class ScriptedModel:
    """Stands in for ChatOpenRouter: answers each invoke with the next scripted reply."""

    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, **kwargs):
        return self

    def invoke(self, messages):
        self.calls.append(messages)
        return type("Reply", (), {"text": self.replies.pop(0)})()


@pytest.fixture()
def brief_model(monkeypatch):
    monkeypatch.setattr(infographic_gen, "_retrieve_prompt_context", lambda **kw: [{"Chunk content": "four hours a day"}])

    def install(replies):
        model = ScriptedModel(replies)
        monkeypatch.setattr(infographic_gen, "ChatOpenRouter", model)
        return model

    return install


STATE = {"user_instruction": "", "source_title": ["deep_work"], "image_aspect_ratio": "9:16"}


def test_the_brief_node_asks_again_after_a_reply_that_is_not_a_brief(brief_model):
    model = brief_model(["I could not decide.", reply()])
    assert infographic_gen.brief_node(STATE)["brief"]["title"] == "Focus Wins"
    assert len(model.calls) == infographic_gen.BRIEF_ATTEMPTS


def test_the_brief_node_fails_when_no_attempt_gives_a_brief(brief_model):
    brief_model(["", "{}"])
    with pytest.raises(ValueError, match="no usable brief"):
        infographic_gen.brief_node(STATE)


# --- a rejected image: the prompt writer rewrites the prompt from the feedback ------------------

REVISE_STATE = {**STATE, "brief": parse_brief(reply()), "prompt_w_context": "ORIGINAL PROMPT",
                "feedback": "legibility 2/5: the label 'Deep hurs' is misspelt"}


def test_the_prompt_writer_gets_the_original_prompt_and_the_feedback(brief_model):
    model = brief_model(["Overview: a calmer layout, larger labels"])
    update = infographic_gen.prompt_revision_node(REVISE_STATE)
    assert update == {"prompt_w_context": "Overview: a calmer layout, larger labels", "feedback": None}
    system, human = model.calls[0]
    assert system.content == infographic_gen.ENHANCER_SYSTEM_PROMPT
    assert "ORIGINAL PROMPT" in human.content and "Deep hurs" in human.content and "Focus Wins" in human.content


def test_a_title_line_in_a_rewrite_is_not_part_of_the_prompt(brief_model):
    brief_model(["Infographic title: Focus Wins\n\nOverview: new"])
    assert infographic_gen.prompt_revision_node(REVISE_STATE)["prompt_w_context"] == "Overview: new"


@pytest.mark.parametrize("replies", [[""], ["Infographic title: only a title"]])
def test_a_rewrite_that_fails_falls_back_to_the_prompt_with_the_feedback(brief_model, replies):
    brief_model(replies)
    update = infographic_gen.prompt_revision_node(REVISE_STATE)
    assert update["prompt_w_context"].startswith("ORIGINAL PROMPT") and "Deep hurs" in update["prompt_w_context"]
    assert update["feedback"] is None


def test_a_model_error_in_the_rewrite_also_falls_back(monkeypatch):
    def broken(**kwargs):
        raise RuntimeError("provider down")

    monkeypatch.setattr(infographic_gen, "ChatOpenRouter", broken)
    assert "Deep hurs" in infographic_gen.prompt_revision_node(REVISE_STATE)["prompt_w_context"]


def test_a_rejected_image_goes_to_the_prompt_writer_before_it_is_drawn_again():
    graph = infographic_gen.builder
    assert ("prompt_revision", "image_generation") in graph.edges
    assert ("image_generation", "prompt_revision") not in graph.edges
    branch = graph.branches["image_critic"]
    [router] = [b.path for b in branch.values()]
    assert router.invoke({"status": "needs_revision"}) == "prompt_revision"


def test_the_redraw_edits_the_previous_attempt_and_adds_no_raw_feedback(monkeypatch):
    seen = {}
    monkeypatch.setattr(infographic_gen, "generate_image", lambda **kw: seen.update(kw) or "tmp/x.png")
    state = {**REVISE_STATE, "prompt_w_context": "REVISED PROMPT", "feedback": None, "img_path": "tmp/old.png"}
    infographic_gen.image_generation_node(state)
    assert seen["reference_image_path"] == "tmp/old.png"
    assert seen["gen_prompt"].startswith("REVISED PROMPT") and "Deep hurs" not in seen["gen_prompt"]
    seen.clear()
    infographic_gen.image_generation_node({**state, "img_path": None})
    assert seen["gen_prompt"] == "REVISED PROMPT" and seen["reference_image_path"] is None


def test_the_best_attempt_ships_with_the_prompt_it_was_drawn_from(monkeypatch):
    """The prompt is rewritten between attempts: out of attempts, the best image's own prompt is kept, not the last."""
    monkeypatch.setattr(infographic_gen, "_data_url", lambda path: "data:")
    monkeypatch.setattr(infographic_gen, "_score_rubric", lambda *a: None)
    monkeypatch.setattr(infographic_gen, "_scores_from", lambda res: SCORES_NOW["scores"])
    monkeypatch.setattr(infographic_gen, "_analyse_image", lambda *a: "report")
    state = {"img_path": "tmp/a.png", "prompt_w_context": "PROMPT A", "review_attempts": 0}

    SCORES_NOW = {"scores": {d: 3.0 for d in infographic_gen.RUBRIC_DIMENSIONS}}
    first = infographic_gen.image_critic_node(state)
    assert first["status"] == "needs_revision" and first["best_prompt"] == "PROMPT A"

    SCORES_NOW["scores"] = {d: 2.0 for d in infographic_gen.RUBRIC_DIMENSIONS}  # the rewrite made it worse
    last = infographic_gen.image_critic_node({**state, **first, "img_path": "tmp/b.png", "prompt_w_context": "PROMPT B",
                                              "review_attempts": infographic_gen.MAX_REVIEW_ATTEMPTS - 1})
    assert last["status"] == "approved"
    assert last["img_path"] == "tmp/a.png" and last["prompt_w_context"] == "PROMPT A"


# --- retrieval: the chunks and the section summaries --------------------------------------------

from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever


class FakeStore:
    """A vector store that returns the same documents for any query and remembers the search it was given."""

    def __init__(self, docs):
        self.docs, self.searches = docs, []

    def as_retriever(self, search_kwargs):
        store = self

        class Retriever(BaseRetriever):
            def _get_relevant_documents(self, query, *, run_manager=None):
                store.searches.append(search_kwargs)
                return list(store.docs)

        return Retriever()


class FirstN:
    """Stands in for the reranker: keeps the first `top_n` candidates in the order they were given."""

    def __init__(self, top_n):
        self.top_n = top_n

    def compress_documents(self, docs, query):
        return list(docs)[:self.top_n]


def chunk(text, summary="S1", **meta):
    return Document(page_content=text, metadata={"start_index": 0, "context_summary": summary, "Title": "Deep Work", **meta})


def summary_doc(text="S1", **meta):
    return Document(page_content=text, metadata={"Title": "Deep Work", "chapter": "Rules", **meta})


@pytest.fixture()
def stores(monkeypatch):
    def install(chunks, summaries):
        chunk_store, summary_store = FakeStore(chunks), FakeStore(summaries)
        monkeypatch.setattr(infographic_gen, "vector_store", chunk_store)
        monkeypatch.setattr(infographic_gen, "summaries_vector_store", summary_store)
        monkeypatch.setattr(infographic_gen, "OpenRouterRerank", FirstN)
        return chunk_store, summary_store

    return install


def test_the_summaries_are_searched_with_the_chunks_under_the_same_filter(stores):
    chunk_store, summary_store = stores([chunk("c1")], [summary_doc("S2")])
    flt = {"book_slug": "deep_work"}
    infographic_gen._search_passages(flt, "q")
    assert chunk_store.searches == [{"k": 75, "filter": flt}] and summary_store.searches == [{"k": 30, "filter": flt}]


def test_the_copies_of_one_section_summary_take_one_slot(stores):
    stores([chunk("c1", "S1")], [summary_doc("S2")] * 5 + [summary_doc("S3")])
    texts = [d.page_content for d in infographic_gen._search_passages({}, "q")]
    assert texts.count("S2") == 1 and texts.count("S3") == 1 and "c1" in texts


def test_a_summary_a_kept_chunk_already_carries_is_not_repeated(stores):
    stores([chunk("c1", "S1")], [summary_doc("S1"), summary_doc("S2")])
    docs = infographic_gen._search_passages({}, "q")
    assert [d.page_content for d in docs if infographic_gen._is_summary(d)] == ["S2"]


def test_a_summary_reads_apart_from_an_excerpt():
    assert infographic_gen._passage(chunk("c1", "S1")) == {"Chunk content": "c1", "Context summary": "S1"}
    assert infographic_gen._passage(summary_doc("S2")) == {"Section summary": "S2", "Chapter": "Rules"}
    assert infographic_gen._passage(summary_doc("S2", chapter=None)) == {"Section summary": "S2"}
    assert infographic_gen._passage(Document(page_content="c", metadata={"start_index": 1}))["Context summary"] == ""


def test_the_context_names_the_source_of_a_summary_in_a_combined_source(stores, monkeypatch):
    stores([chunk("c1")], [summary_doc("S2", Title="Other Book")])
    monkeypatch.setattr(infographic_gen, "get_book_path", lambda t: "combo")
    monkeypatch.setattr(infographic_gen, "is_indexed", lambda slug: True)
    monkeypatch.setattr(infographic_gen, "members_of", lambda slug: [{"slug": "a", "indexed": True}])
    [results] = infographic_gen._retrieve_prompt_context("q", ["Combo"])
    assert {"Section summary": "S2", "Chapter": "Rules", "Source": "Other Book"} in results
    assert all("Source" in r for r in results)
