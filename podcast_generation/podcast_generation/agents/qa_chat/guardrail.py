import logging
import os
import re
from collections.abc import Collection
from typing import Any

log = logging.getLogger(__name__)

from langchain.agents import AgentState
from langchain.agents.middleware import after_agent
from langgraph.config import get_config
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, ToolMessage
from langgraph.runtime import Runtime
from openrouter import OpenRouter
from openrouter.components import DecisionsNoulAnswer, DecisionsNoulQuestionTypedDict

from podcast_generation.services import llm_usage

from ..models import DECISION_JUDGE, set_span_details, track_call

MAX_GROUNDING_ATTEMPTS = 3   # send-backs per turn; afterwards the last answer is accepted as-is
GROUNDED_THRESHOLD = 0.6     # P(grounded) the judge must return for the answer to stand
MAX_JUDGE_CHARS = 80_000     # cap on the findings the judge is shown
MAX_ANSWER_CHARS = 20_000    # cap on the answer (and the question) the judge is shown
EXCERPT_CHARS = 1_500        # how much of a rejected answer the feedback quotes back

FEEDBACK_PREFIX = "[grounding check]"   # marks the guardrail's own feedback messages
CITATION = re.compile(r"\[\[([^\[\]]+)\]\]")  # [[ref]] or [[ref, ref]] in an answer


def is_feedback(message: Any) -> bool:
    """Whether a message is the guardrail's own send-back, not something the user wrote."""
    return isinstance(message, HumanMessage) and str(message.content).startswith(FEEDBACK_PREFIX)


def cited_refs(text: str) -> list[str]:
    """References cited in an answer as [[ref]] (or [[ref, ref]]), in order of first appearance."""
    refs = (r.strip() for m in CITATION.finditer(text) for r in re.split(r"[,;]", m.group(1)))
    return list(dict.fromkeys(r for r in refs if r))


def _findings(messages: list) -> list[dict]:
    """Every passage retrieved in this conversation, keyed by its [[ref]], in first-seen order."""
    seen: set[str] = set()
    hits: list[dict] = []
    for m in messages:
        if isinstance(m, ToolMessage) and isinstance(m.artifact, list):
            for h in m.artifact:
                if isinstance(h, dict) and h.get("ref") and h["ref"] not in seen:
                    seen.add(h["ref"])
                    hits.append(h)
    return hits


def _render_findings(hits: list[dict], cited: Collection[str] = ()) -> str:
    """The findings as the judge reads them, oldest first. Over MAX_JUDGE_CHARS, the passages the answer cites are
    kept before any other, and newer ones before older ones."""
    parts: dict[int, str] = {}  # by position, so the kept ones are read in their original order
    size = 0
    newest_first = reversed(range(len(hits)))
    for i in sorted(newest_first, key=lambda i: hits[i]["ref"] not in cited):  # stable: newest first within both groups
        h = hits[i]
        label = str(h.get("title", "")) + (f" — {h['chapter']}" if h.get("chapter") else "") \
            + (" (summary)" if h.get("kind") == "summary" else "")
        part = f"[[{h['ref']}]] {label}\n{h.get('text', '')}"
        if parts and size + len(part) > MAX_JUDGE_CHARS:
            break
        parts[i] = part
        size += len(part) + 2  # the blank line between passages
    return "\n\n".join(parts[i] for i in sorted(parts))[:MAX_JUDGE_CHARS]  # cuts only a passage too long by itself


def _last_answer(messages: list) -> AIMessage | None:
    """The agent's answer: the last AI message that is not a tool call."""
    for m in reversed(messages):
        if isinstance(m, AIMessage) and not m.tool_calls and str(m.content).strip():
            return m
    return None


def _last_question(messages: list) -> str:
    """The user message that started this turn (the last one that is not guardrail feedback)."""
    for m in reversed(messages):
        if isinstance(m, HumanMessage) and not is_feedback(m):
            return str(m.content)
    return ""


def _turn_attempts(messages: list) -> int:
    """How many times the guardrail has already sent an answer back in this turn."""
    attempts = 0
    for m in reversed(messages):
        if isinstance(m, HumanMessage):
            if is_feedback(m):
                attempts += 1
            else:
                break  # reached the user message that started this turn
    return attempts


GROUNDED_CRITERIA = (
    "Every claim the answer presents as coming from the sources is supported by the finding(s) it cites "
    "with a [[ref]] marker: the cited reference exists among the findings and the passage actually says "
    "what the claim says. Quotations are verbatim from a cited finding. Exact names, numbers and terms "
    "that rest only on a summary finding are marked as coming from a summary. Claims the findings do not "
    "cover are left out, or plainly marked as not covered by the sources or as the assistant's own "
    "inference. Positions of different sources are attributed to their own source, not blended. An answer "
    "that makes no claims about the sources at all (small talk, an acknowledgement, a saved-preference "
    "confirmation, a clarifying question) is grounded. Statements that a diagram or demo is being made, is "
    "ready or could not be made, how it is laid out, or what can be clicked or changed in it are not claims "
    "about the sources: ignore them. A claim about the subject itself is judged against the findings, even "
    "when worded as \"the diagram shows that...\"."
)

UNGROUNDED_CRITERIA = (
    "Any claim presented as coming from the sources that no retrieved finding supports; a [[ref]] marker "
    "that does not exist among the findings or that is attached to a claim the passage does not support; a "
    "quotation that is not verbatim in a cited finding; an invented reference, name, number, statistic, "
    "chapter or page; a content answer that cites nothing although findings were retrieved; source material "
    "answered from outside knowledge; or claims about what the sources say while the findings list is empty "
    "— no passage was retrieved at all to support them."
)

NO_FINDINGS_NOTE = "(No passages were retrieved in this conversation: the assistant answered without calling any search tool.)"

GROUNDED_QUESTION: DecisionsNoulQuestionTypedDict = {
    "type": "noul",
    "instructions": (
        "Is the assistant's answer fully grounded in the retrieved findings below? "
        "Each finding starts with the [[ref]] marker the answer cites it by. Judge only the answer against "
        "the findings: no outside knowledge counts as support."
    ),
    "criteria": {"true": GROUNDED_CRITERIA, "false": UNGROUNDED_CRITERIA},
}


@track_call(name="guardrail.grounding_judge", tags=["guardrail", "judge"], metadata={"model": DECISION_JUDGE, "threshold": GROUNDED_THRESHOLD})
def _grounded_probability(judged: dict[str, Any]) -> float | None:
    """P(answer is grounded) from the decision model, or None when it cannot answer (fail open).

    Tracked as its own Opik span — the raw decisions-API call bypasses LangChain callbacks — and the
    returned probability lands as the span's output, so the judge's verdict is visible per chat turn.
    """
    try:
        with OpenRouter(api_key=os.environ.get("OPENROUTER_API_KEY")) as client:
            res = client.alpha.decisions.create(
                model=DECISION_JUDGE,
                questions={"grounded": GROUNDED_QUESTION},
                state=judged,
            )
        llm_usage.charge_usage(res)
        answer = res.answers.get("grounded")
        if not isinstance(answer, DecisionsNoulAnswer):
            set_span_details(metadata={"fail_open": f"judge gave no yes/no answer ({type(answer).__name__})"})
            log.warning("Grounding judge gave no yes/no answer (%s); failing open", type(answer).__name__)
            return None
        return answer.noul
    except Exception as err:  # a judge outage must not block or loop the agent
        set_span_details(metadata={"fail_open": f"judge call failed: {err}"})
        log.warning("Grounding judge call failed, failing open: %s", err)
        return None


def _feedback(noul: float, rejected: str, *, retrieved: bool) -> str:
    excerpt = " ".join(rejected.split())[:EXCERPT_CHARS]
    if retrieved:
        again = (
            "Answer again from the retrieved passages only: cite a passage with its [[ref]] marker only where "
            "that passage actually supports the claim, remove or explicitly mark as unsupported every claim no "
            "retrieved passage backs, and never invent references, quotes, names or numbers."
        )
    else:
        again = (
            "You answered without retrieving anything from the sources. If the question is about the sources, "
            "search them first (semantic_search_sources, keyword_search_sources, or read_full_source for a "
            "short transcript) and answer only from what you retrieve — never answer a content question from "
            "memory. If the sources do not cover the question, say so plainly."
        )
    return (
        f"{FEEDBACK_PREFIX} Your previous answer was checked against the passages retrieved in this "
        f"conversation and judged not fully grounded (P(grounded)={noul:.2f}, need >= {GROUNDED_THRESHOLD}). "
        f"It began: \"{excerpt}\" {again}"
    )


def _presents_a_figure() -> bool:
    """Whether this run is the turn that tells the user about a finished figure. ChatEngine.stream_figure sets the flag."""
    try:
        return bool((get_config().get("configurable") or {}).get("figure_delivery"))
    except RuntimeError:  # called outside a graph run
        return False


@after_agent(can_jump_to=["model"])
def check_grounding(state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
    """Accept the answer when the decision model says it is grounded; otherwise send it back to the model."""
    messages = state.get("messages", [])
    answer = _last_answer(messages)
    if answer is None:
        return None
    if _turn_attempts(messages) >= MAX_GROUNDING_ATTEMPTS:
        log.warning("Grounding guardrail out of attempts (%d); shipping the last answer", MAX_GROUNDING_ATTEMPTS)
        return None  # out of retries: ship the last answer
    findings = _findings(messages)
    judged = {
        "answer": str(answer.content)[:MAX_ANSWER_CHARS],
        "findings": _render_findings(findings, cited_refs(str(answer.content))) if findings else NO_FINDINGS_NOTE,
    }
    if not _presents_a_figure():  # there the turn starts with the app's message and its picture, not with a question
        judged["question"] = _last_question(messages)[:MAX_ANSWER_CHARS]
    noul = _grounded_probability(judged)
    if noul is None or noul >= GROUNDED_THRESHOLD:
        return None

    # Drop the rejected answer so neither the model nor the chat history keeps it, and tell the model why.
    update: list = [HumanMessage(_feedback(noul, str(answer.content), retrieved=bool(findings)))]
    if answer.id:
        update.insert(0, RemoveMessage(id=answer.id))
    return {"jump_to": "model", "messages": update}
