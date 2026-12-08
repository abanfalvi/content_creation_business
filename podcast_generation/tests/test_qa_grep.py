"""grep_sources: the matching, the passages it makes, and how they are cited."""
import pytest
from langchain_core.messages import ToolMessage

from podcast_generation.agents.qa_chat import grep as g
from podcast_generation.agents.qa_chat import tools
from podcast_generation.agents.qa_chat.agent import AGENT_TOOLS
from podcast_generation.agents.qa_chat.tools import QAChatAgentTools, _grep, _seen_keys
from podcast_generation.services import chat

TEXT = "\n".join([
    "Chapter one",            # 1
    "",                       # 2
    "Index funds beat most managers.",       # 3
    "",                       # 4
    "The fee was 0.5% a year.",              # 5
    "",                       # 6
    "Costs matter more than skill.",         # 7
    "",                       # 8
    "A random walk has no memory.",          # 9
    "",                       # 10
    "Nothing else here.",     # 11
    "Nor here.",              # 12
    "Or here.",               # 13
    "The fee again, and the FEE once more.", # 14
])


def lit(pattern, ignore_case=True):
    return g.compile_pattern(pattern, is_regex=False, ignore_case=ignore_case)


# --- the matching -----------------------------------------------------------------------------

def test_a_match_comes_with_its_neighbouring_lines_and_their_line_numbers():
    [passage] = g.grep(TEXT, lit("random walk"), context_lines=1)
    assert (passage.start, passage.end, passage.matched) == (7, 11, (9,))
    assert passage.text == "Costs matter more than skill.\nA random walk has no memory.\nNothing else here."


def test_blank_lines_are_not_counted_as_context():
    [passage] = g.grep(TEXT, lit("Index funds"), context_lines=2)
    assert passage.text.splitlines() == ["Chapter one", "Index funds beat most managers.", "The fee was 0.5% a year.", "Costs matter more than skill."]
    assert passage.start == 1 and passage.end == 7


def test_matches_whose_surroundings_touch_are_one_passage_and_others_stay_apart():
    near = g.grep(TEXT, lit("fee"), context_lines=0)
    assert [(p.start, p.end, p.matched) for p in near] == [(5, 5, (5,)), (14, 14, (14,))]
    merged = g.grep(TEXT, g.compile_pattern("fee|skill", is_regex=True, ignore_case=True), context_lines=1)
    assert len(merged) == 2 and merged[0].matched == (5, 7)


def test_case_is_ignored_unless_asked_not_to():
    assert g.grep(TEXT, lit("fee"), 0)[-1].matched == (14,)
    assert [p.matched for p in g.grep(TEXT, lit("FEE", ignore_case=False), 0)] == [(14,)]


def test_a_literal_pattern_takes_special_characters_as_they_are():
    assert [p.matched for p in g.grep(TEXT, lit("0.5%"), 0)] == [(5,)]
    assert g.grep(TEXT, lit("0x5%"), 0) == []  # not a wildcard


def test_a_regular_expression_matches_as_one():
    matcher = g.compile_pattern(r"\d+(\.\d+)?%", is_regex=True, ignore_case=True)
    assert [p.matched for p in g.grep(TEXT, matcher, 0)] == [(5,)]


def test_context_is_capped():
    text = "\n".join(f"line {i}" for i in range(1, 40))
    [passage] = g.grep(text, lit("line 20"), context_lines=99)
    assert (passage.start, passage.end) == (20 - g.MAX_CONTEXT_LINES, 20 + g.MAX_CONTEXT_LINES)


def test_a_long_passage_is_cut_around_its_first_match():
    text = "x" * 3000 + " NEEDLE " + "y" * 3000
    [passage] = g.grep(text, lit("needle"), 0)
    assert "NEEDLE" in passage.text and len(passage.text) <= g.PASSAGE_CHARS + 4
    assert passage.text.startswith("… ") and passage.text.endswith(" …")


@pytest.mark.parametrize("pattern", ["", "   ", "x" * (g.MAX_PATTERN_CHARS + 1)])
def test_an_empty_or_overlong_pattern_is_refused(pattern):
    with pytest.raises(g.GrepError):
        g.compile_pattern(pattern, is_regex=False, ignore_case=True)


def test_a_broken_regular_expression_says_so():
    with pytest.raises(g.GrepError, match="not a valid regular expression"):
        g.compile_pattern("(unclosed", is_regex=True, ignore_case=True)


def test_a_pattern_that_backtracks_without_end_is_given_up_on():
    matcher = g.compile_pattern(r"(a|aa)+$", is_regex=True, ignore_case=False)
    with pytest.raises(g.GrepError, match="too long"):
        g.grep("a" * 60 + "b", matcher, 0)


# --- the tool ---------------------------------------------------------------------------------

@pytest.fixture()
def books(monkeypatch):
    texts = {"deep_work": TEXT, "other_book": "The fee here too.\nNothing else."}
    monkeypatch.setattr(tools, "read_book", lambda slug: texts[slug])
    monkeypatch.setattr(tools, "read_meta", lambda slug: {"title": slug.replace("_", " ").title()})
    return texts


def test_every_source_is_searched_and_each_hit_is_a_citable_passage(books):
    text, hits = _grep(["deep_work", "other_book"], lit("fee"), 0, 1, set())
    assert [(h["title"], h["chapter"], h["kind"]) for h in hits] == [
        ("Deep Work", "lines 5-5", "lines"), ("Deep Work", "lines 14-14", "lines"), ("Other Book", "lines 1-1", "lines")]
    assert len({h["ref"] for h in hits}) == 3 and all(h["ref"] in text for h in hits)
    assert text.startswith("3 matching lines in 3 passages; page 1 of 1.")


def test_a_cited_grep_passage_reaches_the_answers_sources(books):
    _, hits = _grep(["deep_work"], lit("random walk"), 0, 1, set())
    known = chat._hits_by_ref([ToolMessage("x", tool_call_id="1", artifact=hits)])
    [cited] = chat._cited_sources(f"Memoryless [[{hits[0]['ref']}]] and invented [[nope-L1-2]].", known)
    assert cited["kind"] == "lines" and cited["chapter"] == "lines 9-9" and "random walk" in cited["text"]


def test_passages_come_in_pages_and_the_text_says_how_to_get_the_rest(books):
    books["deep_work"] = "\n".join(f"fee {i}\nfiller {i}\nfiller" for i in range(20))  # apart, so each match is a passage of its own
    first, hits1 = _grep(["deep_work"], lit("fee"), 0, 1, set())
    last, hits3 = _grep(["deep_work"], lit("fee"), 0, 3, set())
    assert "page 1 of 3" in first and "page=2" in first and len(hits1) == g.PASSAGES_PER_PAGE
    assert "page 3 of 3" in last and "page=" not in last and len(hits3) == 4
    _, beyond = _grep(["deep_work"], lit("fee"), 0, 99, set())
    assert [h["chunk_idx"] for h in beyond] == [h["chunk_idx"] for h in hits3]  # a page past the end is the last one


def test_a_passage_already_shown_in_the_conversation_is_not_sent_again(books):
    _, hits = _grep(["deep_work"], lit("fee"), 0, 1, set())
    seen = _seen_keys([ToolMessage("x", tool_call_id="1", artifact=hits[:1])])
    text, shown = _grep(["deep_work"], lit("fee"), 0, 1, seen)
    assert text.count("Excerpt:") == 1 and "already retrieved earlier" in text and len(shown) == 2


def test_no_match_says_what_was_searched_and_what_to_try(books):
    text, hits = _grep(["deep_work"], lit("zebra"), 0, 1, set())
    assert hits == [] and "No line of the 1 selected sources matches" in text


def test_a_source_whose_text_is_gone_is_named_not_fatal(books, monkeypatch):
    def read(slug):
        if slug == "other_book":
            raise FileNotFoundError(slug)
        return TEXT

    monkeypatch.setattr(tools, "read_book", read)
    text, hits = _grep(["deep_work", "other_book"], lit("fee"), 0, 1, set())
    assert len(hits) == 2 and "could not be read" in text


def test_the_tool_is_offered_without_its_runtime_argument():
    assert QAChatAgentTools.grep_sources in AGENT_TOOLS
    assert set(QAChatAgentTools.grep_sources.args) == {"pattern", "is_regex", "ignore_case", "context_lines", "page"}
