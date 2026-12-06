import json
import logging
import os
import re
import uuid
from functools import cache
from string import Template
import base64
from typing import Any, Dict, List
from pathlib import Path

from langchain_core.messages import HumanMessage, SystemMessage
from openrouter import OpenRouter
from openrouter.components import DecisionsResponse, DecisionsScoreAnswer
from langgraph.graph import StateGraph, START, END
from langchain_classic.retrievers import MergerRetriever
from langchain_core.documents import Document
from langchain_openrouter import ChatOpenRouter

from podcast_generation import data_store
from podcast_generation.settings import project_path
from podcast_generation.book_preprocessing.source_meta import is_indexed
from podcast_generation.book_preprocessing.combined import members_of
from podcast_generation.book_preprocessing.store import summaries_vector_store, vector_store
from podcast_generation.reranker import OpenRouterRerank

from podcast_generation.services import llm_usage

from .img_gen_tools import generate_image
from .image_rubric import (
    RUBRIC_DIMENSIONS, CRITICAL_DIMENSIONS, PASS_AVERAGE_SCORE, MIN_DIMENSION_SCORE, CRITICAL_MIN_SCORE,
    DIMENSION_FOCUS, parse_vlm_scores, score_question, vlm_prompt,
)
from .brief import Brief, MAX_LABEL_CHARS, MAX_SECTIONS, MAX_VALUE_CHARS, parse_brief
from .state import InfographicWorkflowState

from ...models import (
    track, track_call, set_span_details, versioned_prompt, link_prompts,
    PROMPT_ENHANCER_MODEL, IMG_CRITIC_DECISION_MODEL, IMG_CRITIC_MODEL,
)
from .utils import checkpointer
from ...content_specialists.utils import get_book_path

log = logging.getLogger(__name__)

# The prompt enhancer writes the final image prompt; the user's instruction is only steering. Its prompt lists the
# critic's rubric, taken from `image_rubric` so that what it designs for is what the reviewer scores.
_ENHANCER_TEMPLATE, ENHANCER_PROMPT_VERSION = versioned_prompt(
    "infographic/prompt_enhancer", Path(__file__).parent / "prompt_enhancer.md")
ENHANCER_SYSTEM_PROMPT = _ENHANCER_TEMPLATE.replace(
    "{rubric}", "\n".join(f"- **{d}**: {DIMENSION_FOCUS[d]}" for d in RUBRIC_DIMENSIONS))

# The brief writer fixes the facts and their size before anything is designed (see `brief`).
_BRIEF_TEMPLATE, BRIEF_PROMPT_VERSION = versioned_prompt(
    "infographic/brief_writer", Path(__file__).parent / "brief_writer.md")
BRIEF_SYSTEM_PROMPT = Template(_BRIEF_TEMPLATE).substitute(
    max_sections=MAX_SECTIONS, max_label=MAX_LABEL_CHARS, max_value=MAX_VALUE_CHARS)
BRIEF_ATTEMPTS = 2  # a reply that is not the JSON asked for is worth one more try, not more

DEFAULT_CONTEXT_QUERY = "The main ideas, key findings, numbers and conclusions"  # when the user gave no steering
MAX_REVIEW_ATTEMPTS = 3
VLM_TEMPERATURES = (0.4, 0.9)  # one VLM attempt each; a second only if the first reply was empty (reasoning loop)
INFOGRAPHIC_DIR ="tmp/infographics"  # one file per generation attempt, relative to the project root

RERANK_TOP_N = 6  # passages kept per source, chunks and summaries together


def _is_summary(doc: Document) -> bool:
    return "start_index" not in doc.metadata  # only real chunks carry it; the summaries come from the other collection


def _search_passages(flt: dict, query: str) -> list[Document]:
    """The passages of one source that best answer the query: its chunks and its section summaries, reranked together.
    A summary is what a query about the gist of a section matches best, and an infographic asks for the gist.

    Every chunk of a section is stored with its own copy of the section's summary, so the copies are dropped before
    the reranker sees them (else they would fill its slots with one text). A summary that a kept chunk already
    carries as its context summary is dropped too: it is already in the results."""
    merged = MergerRetriever(retrievers=[
        vector_store.as_retriever(search_kwargs={"k": 75, "filter": flt}),
        summaries_vector_store.as_retriever(search_kwargs={"k": 30, "filter": flt}),
    ])
    candidates: list[Document] = []
    summaries: set[str] = set()
    for doc in merged.invoke(query):
        if _is_summary(doc):
            if doc.page_content in summaries:
                continue
            summaries.add(doc.page_content)
        candidates.append(doc)
    ranked = OpenRouterRerank(top_n=RERANK_TOP_N).compress_documents(candidates, query)
    carried = {d.metadata.get("context_summary") for d in ranked if not _is_summary(d)}
    return [d for d in ranked if not (_is_summary(d) and d.page_content in carried)]


def _passage(doc: Document) -> Dict[str, str]:
    """A passage as the brief writer reads it. A chunk is an excerpt with the summary of its section; a summary stands
    alone, under its own key, so the writer can tell what a model wrote about a section from the source's own words."""
    if _is_summary(doc):
        return {"Section summary": doc.page_content, **({"Chapter": doc.metadata["chapter"]} if doc.metadata.get("chapter") else {})}
    return {"Chunk content": doc.page_content, "Context summary": doc.metadata.get("context_summary", "")}


def _retrieve_prompt_context(query: str, source_titles: List[str], chapter: str | None = None) -> List[Dict[str, str]]:
    "Retrieve information to provide context for the user's prompt for image generation"
    combined_results = []
    for s_title in source_titles:
        slug = get_book_path(s_title)
        if not is_indexed(slug):  # an empty result would read as "the source does not say this"
            combined_results.append({"Chunk content": _get_source_content(s_title)})
            continue  # a short transcript has no chunks to search: its whole text is the context
        # Filter on the slug, so a title and its filename form are interchangeable. A combined source searches
        # every member that has chunks (short transcripts have none and are only in the text file).
        members = [m for m in members_of(slug) if m["indexed"]]
        clauses = [{"book_slug": {"$in": [m["slug"] for m in members]}} if members else {"book_slug": slug}]
        if chapter:
            clauses.append({"chapter": chapter})
        flt = clauses[0] if len(clauses) == 1 else {"$and": clauses}
        docs = _search_passages(flt, query)
        results = [_passage(doc) for doc in docs]
        if members:  # say which source each passage is from, so the claim is attributed to the right one
            for item, doc in zip(results, docs):
                item["Source"] = doc.metadata.get("Title", "")
        combined_results.append(results)
    return combined_results

def _get_source_content(source_title: str, offset: int = 1) -> str:
    title = get_book_path(source_title)
    lines = data_store.read_text(f"{title}/book_content.md").splitlines(keepends=True)
    return "".join(f"{i}\t{line}" for i, line in enumerate(lines, start=offset))

def rubric_failures(scores: dict[str, float]) -> tuple[float, list[str]]:
    """The average of the scored dimensions, and the reasons the scores do not clear the bar (empty = passes)."""
    average = sum(scores.values()) / len(scores) if scores else 0.0
    reasons = []
    if average < PASS_AVERAGE_SCORE:
        reasons.append(f"average {average:.2f}/5 is below {PASS_AVERAGE_SCORE}")
    for dim, s in scores.items():
        floor = CRITICAL_MIN_SCORE if dim in CRITICAL_DIMENSIONS else MIN_DIMENSION_SCORE
        if s < floor:
            reasons.append(f"{dim} {s:.2f}/5 is below its floor of {floor}")
    return average, reasons


def evaluate_rubric(scores: dict[str, float], attempts: int = 0) -> dict:
    """Pass or fail the decision model's rubric scores. The image ships only when the average reaches
    PASS_AVERAGE_SCORE and no dimension is under its floor (the critical ones, content and legibility, have a
    higher floor), or when the review attempts are exhausted. A fail carries its reasons under `failures`; the
    caller has the VLM explain them and turns that into the feedback the prompt writer rewrites the prompt from."""
    update = {"review_attempts": attempts + 1, "rubric_scores": scores}
    average, reasons = rubric_failures(scores)
    update["average_score"] = average
    if not reasons:
        return {**update, "status": "approved", "feedback": None}
    if attempts + 1 >= MAX_REVIEW_ATTEMPTS:
        log.warning("Infographic out of review attempts (%d); shipping the best version. Last failures: %s",
                    MAX_REVIEW_ATTEMPTS, "; ".join(reasons))
        return {**update, "status": "approved", "feedback": None, "exhausted": True}
    return {**update, "status": "needs_revision", "failures": reasons}


def _revision_feedback(scores: dict[str, float], reasons: list[str], report: str | None) -> str:
    """What the next generation must fix: the failing dimensions, with the VLM's inspection report, or, if the VLM
    could not be reached, with what each dimension asks for."""
    weak = [dim for dim, s in scores.items() if s < PASS_AVERAGE_SCORE]  # every floor is below the pass average
    head = f"A strict review failed the previous image ({'; '.join(reasons)}).\n"
    if report is None:
        details = "\n".join(f"- {dim} ({scores[dim]:.1f}/5): {DIMENSION_FOCUS[dim]}" for dim in weak)
        return head + f"Improve these dimensions:\n{details}"
    return head + f"Inspector's report on the previous image:\n{report}"


# --- Graph nodes ----------------------------------------------------------
@track_call(name="infographic_brief_writer", tags=["brief_writer"], metadata={"model": PROMPT_ENHANCER_MODEL})
def brief_node(state: InfographicWorkflowState) -> dict:
    """Retrieve the passages and distil them into the brief: the only facts the prompt writer will see."""
    # The steering is optional; with none, search for what a source is mostly about.
    query = (state.get("user_instruction") or "").strip() or DEFAULT_CONTEXT_QUERY
    retrieved_context = _retrieve_prompt_context(source_titles=state.get("source_title"), query=query)
    brief_model = ChatOpenRouter(model=PROMPT_ENHANCER_MODEL, temperature=0.2, max_retries=2, max_tokens=32000)
    link_prompts(BRIEF_PROMPT_VERSION)
    messages = [SystemMessage(BRIEF_SYSTEM_PROMPT), HumanMessage(_brief_input(state.get("user_instruction"), retrieved_context))]
    failure: ValueError | None = None
    for attempt in range(1, BRIEF_ATTEMPTS + 1):
        try:
            return {"brief": parse_brief(brief_model.invoke(messages).text)}
        except ValueError as err:  # also an empty reply: a model that reasons can spend its whole limit thinking
            failure = err
            log.warning("Infographic brief attempt %d/%d unusable: %s", attempt, BRIEF_ATTEMPTS, err)
    raise ValueError(f"The brief writer returned no usable brief ({failure})") from failure


def _brief_input(user_instruction: str | None, retrieved_context: Any) -> str:
    steering = (user_instruction or "").strip() or "(none given: choose the most important message in the source context)"
    return (f"Steering instructions:\n{steering}\n\n"
            f"Source context:\n{json.dumps(retrieved_context, ensure_ascii=False, indent=1, default=str)}")


@track_call(name="infographic_prompt_extender", tags=["prompt_extender"], metadata={"model": PROMPT_ENHANCER_MODEL})
def contextualizer_node(state: InfographicWorkflowState) -> dict:
    """Design the picture from the brief and write the image prompt."""
    # PROMPT_ENHANCER_MODEL reasons before it writes (~7k tokens here): at 4096 it spent them all thinking and wrote nothing.
    prompt_enhancer_model = ChatOpenRouter(model=PROMPT_ENHANCER_MODEL, temperature=0.3, max_retries=2, max_tokens=32000)
    link_prompts(ENHANCER_PROMPT_VERSION)  # Opik shows which version of the enhancer prompt wrote this image prompt
    extended_prompt = prompt_enhancer_model.invoke([
        SystemMessage(ENHANCER_SYSTEM_PROMPT),
        HumanMessage(_enhancer_input(state.get("user_instruction"), state.get("image_aspect_ratio"), state["brief"])),
    ])
    title, prompt = split_title(extended_prompt.text)
    if not prompt:  # an empty prompt would pass the generation node's None check and draw something unrelated
        raise ValueError("The prompt enhancer returned no prompt (a model that reasons can spend its whole token limit thinking)")
    return {"prompt_w_context": prompt, **({"title": title} if title else {})}


_TITLE_LINE = re.compile(r"^[\W_]*infographic\s+title[\W_]*?[:\-][\W_]*(.*)$", re.I)  # tolerates **bold** and a heading mark
TITLE_MAX_CHARS = 120  # the max_length the API enforces on titles (api/routes.py)


def split_title(text: str) -> tuple[str | None, str]:
    """The enhancer's reply as (the title it named, the image prompt). The title is its first line, `Infographic title:
    ...`; it is not part of the prompt. A reply without one still works: no title, and the whole reply is the prompt."""
    text = text.strip()
    first, _, rest = text.partition("\n")
    match = _TITLE_LINE.match(first.strip())
    if not match:
        return None, text
    title = " ".join(match.group(1).replace("*", " ").replace("`", " ").split()).strip("\"'“”‘’")[:TITLE_MAX_CHARS]
    return title or None, rest.strip()


def _enhancer_input(user_instruction: str | None, aspect_ratio: str | None, brief: Brief) -> str:
    """The enhancer's per-run input: the user's steering, the image shape and the brief (its only facts)."""
    steering = (user_instruction or "").strip() or "(none given: design for the brief's main message)"
    return (f"Steering instructions:\n{steering}\n\n"
            f"Aspect ratio: {aspect_ratio or 'unspecified'}\n\n"
            f"Brief:\n{json.dumps(brief, ensure_ascii=False, indent=1)}")

@track_call(name="infographic_prompt_revision", tags=["prompt_extender"], metadata={"model": PROMPT_ENHANCER_MODEL})
def prompt_revision_node(state: InfographicWorkflowState) -> dict:
    """A strict review rejected the image: the prompt writer gets the original prompt and the reviewer's feedback and
    writes the prompt again. The next draw is made from that prompt, so what was wrong is fixed where the image is
    designed. If the rewrite fails, the feedback is appended to the original prompt instead: the passes already
    paid for must not be lost to a failed rewrite."""
    prompt, feedback = state["prompt_w_context"], state.get("feedback") or ""
    try:
        prompt_enhancer_model = ChatOpenRouter(model=PROMPT_ENHANCER_MODEL, temperature=0.3, max_retries=2, max_tokens=32000)
        link_prompts(ENHANCER_PROMPT_VERSION)
        reply = prompt_enhancer_model.invoke([
            SystemMessage(ENHANCER_SYSTEM_PROMPT),
            HumanMessage(_revision_input(state.get("user_instruction"), state.get("image_aspect_ratio"), state["brief"],
                                         prompt, feedback)),
        ])
        _, revised = split_title(reply.text)  # a title line, if the writer repeats it, is not part of the prompt
        if not revised:
            raise ValueError("the prompt writer returned no revised prompt")
    except Exception as err:  # noqa: BLE001 - the original prompt with the feedback is still a usable revision
        log.warning("Infographic prompt revision failed, appending the feedback to the prompt instead: %s", err)
        revised = f"{prompt}\n\nA strict reviewer rejected the previous image. Fix every problem below.\n{feedback}"
    return {"prompt_w_context": revised, "feedback": None}


def _revision_input(user_instruction: str | None, aspect_ratio: str | None, brief: Brief, prompt: str,
                    feedback: str) -> str:
    """The prompt writer's input for a rewrite: what it receives the first time, plus the prompt the rejected image
    was drawn from and the reviewer's feedback on it."""
    return (_enhancer_input(user_instruction, aspect_ratio, brief)
            + f"\n\nRevision: the image drawn from the prompt below was rejected by the strict reviewer. "
              f"Rewrite the prompt so that the next image fixes the problems.\n\n"
              f"Original prompt:\n{prompt}\n\nReviewer feedback:\n{feedback}")


def image_generation_node(state: InfographicWorkflowState) -> dict:
    prompt = state.get("prompt_w_context")
    assert prompt is not None, "The image generation prompt cannot be of type None"

    reference_image = state.get("img_path")  # only a redraw has one: the previous attempt
    if reference_image:
        prompt += (
            "\n\nThe attached image is the previous attempt at this infographic, which a strict reviewer rejected. "
            "Edit it to follow the prompt above: keep the layout, the palette and everything that was right, and "
            "fix what the prompt now asks for differently. Spell every word exactly as given in the content, and "
            "use only the facts and numbers stated above."
        )

    img_path = generate_image(
        gen_prompt=prompt,
        aspect_ratio=state.get("image_aspect_ratio"),
        output_path=f"{INFOGRAPHIC_DIR}/{uuid.uuid4().hex}.png",
        reference_image_path=reference_image
    )
    return {"img_path": img_path}


def _data_url(path: str) -> str:
    return "data:image/png;base64," + base64.b64encode(project_path(path).read_bytes()).decode()


@track_call(name="infographic_critic.vlm_analysis", tags=["critic"], metadata={"model": IMG_CRITIC_MODEL},
            ignore_arguments=["data_url"])
def _analyse_image(data_url: str, prompt: str, scores: dict[str, float] | None) -> str:
    """A detailed, defect-hunting report that says what to fix.

    With the decision model's failing `scores` this is the second stage, run only for an image that failed. With
    `scores=None` the decision model is down and the VLM is the reviewer: its report must also end in a parseable
    `## Scores` section (see `parse_vlm_scores`), and a reply without one counts as empty.

    IMG_CRITIC_MODEL always reasons first (low effort and "disabled" are both ignored) and answers with nothing if the
    cap runs out while it is still thinking (finish_reason "length"). On a tile-covered image it sometimes falls into a
    repetition loop in its reasoning (`- blue tile with "f" single.` hundreds of times). That happens on some runs
    and not others, and is likelier at low temperature, so an empty reply is retried once at a higher temperature.
    The report is free text: a schema would only add a way to fail, and it goes into a prompt as text.
    """
    message = HumanMessage(content=[
        {"type": "text", "text": vlm_prompt(prompt, scores)},
        {"type": "image_url", "image_url": {"url": data_url}},
    ])
    last_meta: dict[str, Any] = {}
    for attempt, temperature in enumerate(VLM_TEMPERATURES, start=1):
        vlm = ChatOpenRouter(model=IMG_CRITIC_MODEL, temperature=temperature, max_retries=2, timeout=400000,
                             max_tokens=24000)
        reply = vlm.invoke([message])
        report = reply.text.strip()
        usage = reply.usage_metadata or {}
        reasoning = reply.additional_kwargs.get("reasoning_content") or reply.additional_kwargs.get("reasoning") or ""
        usable = bool(report) and (scores is not None or parse_vlm_scores(report) is not None)
        last_meta = {
            "role": "inspector" if scores is not None else "reviewer",
            "attempt": attempt,
            "temperature": temperature,
            "finish_reason": reply.response_metadata.get("finish_reason"),
            "output_tokens": usage.get("output_tokens"),
            "reasoning_tokens": (usage.get("output_token_details") or {}).get("reasoning"),
            "report_chars": len(report),
            "reasoning_chars": len(reasoning),
        }
        # Opik shows the metadata and the model's own words on the span (even for an empty reply, where the span
        # would otherwise have no output) and the log shows them in the terminal.
        set_span_details(metadata=last_meta, output={"report": report, "reasoning": reasoning})
        log.info("Infographic VLM critic: %s\n--- reasoning ---\n%s\n--- report ---\n%s", last_meta, reasoning, report)
        if usable:
            return report
        log.warning("Infographic VLM critic gave no usable %s (%s)%s", "report" if scores is not None else
                    "review with scores", last_meta, "; retrying" if attempt < len(VLM_TEMPERATURES) else "")
    raise ValueError(f"the VLM gave no usable report ({last_meta})")


@track_call(name="infographic_critic.score_rubric", tags=["judge"],
            metadata={"model": IMG_CRITIC_DECISION_MODEL, "pass_average": PASS_AVERAGE_SCORE},
            ignore_arguments=["data_url"])
def _score_rubric(data_url: str, prompt: str) -> DecisionsResponse:
    """First stage: the decision model scores every dimension at once, looking at the image itself."""
    state: list[Any] = [
        {"type": "text", "text": "Infographic under review. It was generated from this prompt:\n---\n" + prompt
                                 + "\n---\nThe image:"},
        {"type": "image_url", "image_url": {"url": data_url}},
    ]
    with OpenRouter(api_key=os.environ.get("OPENROUTER_API_KEY")) as client:
        res = client.alpha.decisions.create(
            model=IMG_CRITIC_DECISION_MODEL,
            questions={dim: score_question(dim) for dim in RUBRIC_DIMENSIONS},
            state=state,
        )
    llm_usage.charge_usage(res)
    # Per dimension: the 0-4 score, the probability the model put on each level, and the chosen criteria legend.
    set_span_details(metadata={"answers": {
        dim: ans.model_dump(exclude_none=True) for dim, ans in res.answers.items()
    }})
    return res


def _scores_from(res: DecisionsResponse) -> dict[str, float]:
    """Each answered dimension on the 1-5 scale (a score question answers 0..4). Refused or missing ones are left out."""
    scores = {}
    for dim in RUBRIC_DIMENSIONS:
        answer = res.answers.get(dim)
        if isinstance(answer, DecisionsScoreAnswer):
            scores[dim] = round(answer.score + 1, 2)
        else:
            log.warning("Infographic critic: no score for %s (%s)", dim, type(answer).__name__)
    return scores


def image_critic_node(state: InfographicWorkflowState) -> dict:
    """Strict rubric review. The decision model scores the image first; only if the scores fail does the VLM
    inspect it, dimension by dimension, and its findings go to the prompt writer as the feedback, who rewrites the prompt before the next draw.

    If the decision model is down, the VLM reviews the image and scores it itself. If that is down too, the image
    ships unreviewed: regenerating would not fix an outage."""
    img_path = state.get("img_path")
    prompt = state.get("prompt_w_context")
    assert img_path and prompt, "The critic needs a generated image and the prompt it came from"
    attempts = state.get("review_attempts", 0)
    data_url = _data_url(img_path)

    scores: dict[str, float] = {}
    report: str | None = None  # the VLM's report, if the VLM already had to review the image
    try:
        scores = _scores_from(_score_rubric(data_url, prompt))
    except Exception as err:
        log.warning("Infographic decision model failed: %s", err)
    if not scores:
        log.warning("Infographic decision model gave no scores, routing the review to the VLM")
        try:
            report = _analyse_image(data_url, prompt, None)
            scores = parse_vlm_scores(report) or {}
        except Exception as err:
            log.warning("Infographic VLM review failed too: %s", err)
        if not scores:
            log.warning("Infographic critic is unavailable, shipping the image unreviewed")
            return {"status": "approved", "feedback": None, "review_attempts": attempts + 1}

    update = evaluate_rubric(scores, attempts)
    failures = update.pop("failures", None)
    if failures:  # the scores flag a problem: now the VLM finds out exactly what is wrong
        if report is None:  # (a VLM that already reviewed the image has just written that report)
            try:
                report = _analyse_image(data_url, prompt, scores)
            except Exception as err:  # the scores alone still make a usable (less specific) feedback
                log.warning("Infographic VLM analysis failed, giving score-only feedback: %s", err)
        update["feedback"] = _revision_feedback(scores, failures, report)
    # Keep the best attempt so far: if the attempts run out, that one ships rather than merely the last. The prompt
    # is kept with it, because the prompt is rewritten between attempts and the shipped image came from this one.
    if update["average_score"] > state.get("best_average", -1.0):
        update["best_img_path"], update["best_average"], update["best_scores"], update["best_prompt"] = (
            img_path, update["average_score"], scores, prompt)
    if update.pop("exhausted", False):  # ship the best attempt, with the scores and the prompt it earned
        best = {**state, **update}
        update["img_path"], update["rubric_scores"], update["average_score"], update["prompt_w_context"] = (
            best["best_img_path"], best["best_scores"], best["best_average"], best["best_prompt"])
    return update

builder = StateGraph(InfographicWorkflowState)
builder.add_node("brief_writing", brief_node)
builder.add_node("prompt_contextualization", contextualizer_node)
builder.add_node("prompt_revision", prompt_revision_node)
builder.add_node("image_generation", image_generation_node)
builder.add_node("image_critic", image_critic_node)

builder.add_edge(START, "brief_writing")
builder.add_edge("brief_writing", "prompt_contextualization")
builder.add_edge("prompt_contextualization", "image_generation")
builder.add_edge("image_generation", "image_critic")
builder.add_conditional_edges(
    "image_critic",
    lambda state: END if state["status"] == "approved" else "prompt_revision",
)
builder.add_edge("prompt_revision", "image_generation")

@cache
def get_image_gen_workflow():
    """Compile the production workflow on first use, not at import time."""
    # UNHOOKED (memory): store=get_shared_store() (lessons-learned traces)
    return track(builder.compile(checkpointer))


def __getattr__(name: str):
    # `from ...infographic_gen import image_gen_workflow` keeps working; it builds the graph on first access.
    if name == "image_gen_workflow":
        return get_image_gen_workflow()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

