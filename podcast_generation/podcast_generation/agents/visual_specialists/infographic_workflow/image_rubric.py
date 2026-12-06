"""The strict rubric an infographic is judged on.

Two stages use it:
  1. The decision model (IMG_CRITIC_DECISION_MODEL) looks at the image and scores each dimension on the anchored
     1-5 scale below (one `score` question per dimension).
  2. Only when those scores fail, the VLM (IMG_CRITIC_MODEL) inspects the image and writes concrete, per-dimension
     findings (a free-text report), which become the feedback for the next generation.

A score question answers on 0..N-1 for N criteria, so level i of `LEVELS` is the score i + 1.
"""
import re

from openrouter.components import DecisionsScoreQuestionTypedDict

# Every dimension must clear MIN_DIMENSION_SCORE; the critical ones must clear CRITICAL_MIN_SCORE.
PASS_AVERAGE_SCORE = 4.25
MIN_DIMENSION_SCORE = 3.5
CRITICAL_MIN_SCORE = 4.0

RUBRIC_DIMENSIONS = (
    "content_accuracy",
    "text_legibility",
    "layout_hierarchy",
    "visual_design",
    "information_design",
    "focus_completeness",
    "ai_artifacts",
)
CRITICAL_DIMENSIONS = ("content_accuracy", "text_legibility")

# What each dimension asks of the image, for both the VLM checklist and the decision question.
DIMENSION_FOCUS = {
    "content_accuracy": (
        "Do the facts, numbers, names, labels and claims in the image match the request and the source context "
        "it was generated from? Is anything invented, wrong, misattributed or missing that the request asked for?"
    ),
    "text_legibility": (
        "Is every piece of text correctly spelled, fully readable at normal viewing size, high-contrast, and free of "
        "garbled letters, pseudo-words, clipped, overlapped, warped or cut-off text?"
    ),
    "layout_hierarchy": (
        "Is there an unmistakable title and reading order? Are sections grouped, aligned on a consistent grid, "
        "evenly spaced and balanced, with no overlaps, collisions, crowding or clipping at the edges?"
    ),
    "visual_design": (
        "Is the colour palette cohesive and restrained, the icon/illustration style consistent, contrast and emphasis "
        "deliberate, and the overall look professional and publication-grade?"
    ),
    "information_design": (
        "Do the charts, diagrams, icons, arrows and connectors encode the information correctly and unambiguously? "
        "Are proportions truthful, relationships and directions clear, and every visual labelled?"
    ),
    "focus_completeness": (
        "Is there one clear main message that can be skimmed in about ten seconds? Are all requested key points "
        "present, and does every element earn its place, without being overloaded or sparse?"
    ),
    "ai_artifacts": (
        "Is the image free of generation artifacts: melted or warped shapes, duplicated or merged elements, "
        "malformed icons or figures, nonsense glyphs, stray marks, odd textures, watermarks?"
    ),
}

# Level i (0-based) is the score i + 1. Anchors are deliberately demanding: a 5 is flawless, a 4 has one minor blemish.
LEVELS = {
    "content_accuracy": [
        "Largely off-topic or contradicts the request and source; invented figures or claims.",
        "Right topic, but several facts, numbers or labels are wrong, invented or unsupported by the source context.",
        "Mostly right, but at least one wrong, unsupported or misattributed fact, number or label, or a requested key point is missing.",
        "Every fact, number and label matches the context; at most one trivial omission or loose paraphrase.",
        "Every fact, number and label verifiably matches the source context; all requested key points present; nothing invented.",
    ],
    "text_legibility": [
        "Most text is garbled, pseudo-words or unreadable.",
        "Several misspelled or garbled words, or text too small or low-contrast to read at normal size.",
        "Readable overall, but at least one misspelled, garbled or cut-off word, or noticeably small or low-contrast text.",
        "All text is correctly spelled and readable; only a trivial issue such as one slightly tight label.",
        "Every word is correctly spelled and crisp, with strong contrast and sizes that fit the hierarchy; nothing clipped, overlapped or warped.",
    ],
    "layout_hierarchy": [
        "No discernible structure; elements overlap or are scattered chaotically.",
        "Structure is unclear: ambiguous reading order, uneven spacing, elements collide or crowd the edges.",
        "Structure is visible but flawed: weak title or section emphasis, misalignment, uneven gutters, or crowded or empty regions.",
        "Clear title, logical reading order, grouped sections and mostly aligned; one minor spacing flaw.",
        "Immediate hierarchy: unmistakable title, obvious reading path, consistent grid and margins, balanced whitespace, no overlaps or edge clipping.",
    ],
    "visual_design": [
        "Clashing colours and inconsistent styles; looks amateurish.",
        "Palette or style is inconsistent, contrast is poor, or decoration clutters the content.",
        "Acceptable but generic or inconsistent: mixed icon styles, too many colours, uneven emphasis.",
        "Cohesive palette and consistent style with a professional look; one minor inconsistency.",
        "Publication-grade: restrained cohesive palette, consistent icon/illustration style, deliberate contrast and emphasis.",
    ],
    "information_design": [
        "The visuals do not convey the information, or are purely decorative or misleading.",
        "Charts, diagrams or icons exist but are unlabelled, wrongly proportioned, or leave relationships and arrows ambiguous.",
        "Visuals mostly convey the information, but a label, axis, legend, arrow direction or proportion is unclear or inconsistent.",
        "Visuals convey the information correctly with clear labels and proportions; one minor ambiguity.",
        "Every chart, diagram, icon and connector encodes the information correctly and unambiguously, labelled, with truthful proportions.",
    ],
    "focus_completeness": [
        "No clear message, or almost empty.",
        "The message is buried: either an overloaded wall of elements or most key points missing.",
        "The main message is findable but the density is off, or a couple of key points are missing.",
        "One clear main message, key points covered, comfortable density; one minor excess or gap.",
        "One unmistakable main message, every requested key point present, each element earns its place, skimmable in about ten seconds.",
    ],
    "ai_artifacts": [
        "Obvious distortions throughout: melted shapes, extra limbs, nonsense symbols.",
        "Several clear artifacts: warped shapes, duplicated elements, pseudo-glyphs or stray marks.",
        "One or two noticeable artifacts: a malformed icon, a stray glyph, an odd texture, a clipped element.",
        "Clean at normal size; only a tiny flaw visible under close inspection.",
        "No artifacts under close inspection: clean shapes, lines, icons and text edges; no watermark, stray marks, or duplicated or merged elements.",
    ],
}


def score_question(dimension: str) -> DecisionsScoreQuestionTypedDict:
    """The decision-model question for one dimension: an ordered `score` question over its five anchored levels."""
    return {
        "type": "score",
        "instructions": (
            f"You are a strict art director reviewing an infographic. Judge ONLY the dimension '{dimension}': "
            f"{DIMENSION_FOCUS[dimension]} Look closely at the image itself. "
            "Pick the lowest level whose description applies: any defect you can point to caps the score, and a "
            "top level is only for an image with no defect on this dimension. Do not give credit for intent or effort."
        ),
        "criteria": LEVELS[dimension],
    }


VLM_ANALYSIS_PROMPT = """{role}
{scores}
The infographic was generated from this prompt:
---
{prompt}
---

Inspect the whole image region by region (title, each section, each chart or diagram, margins, corners). Read every \
piece of real text (titles, headings, labels, captions). Compare the facts, numbers and labels against the prompt above. Be specific: \
quote text, name the region, say what is wrong and what it should be. Assume nothing is correct until you have checked \
it. Do not soften findings, and do not mention a strength unless it is relevant to a dimension.

Dimensions to report on:
{dimensions}

Keep your thinking short. Never enumerate elements one by one: summarise repeated or similar elements in one line, \
and stop checking a region as soon as you have the finding.

Write the report in markdown, under these headings and nothing else:
## Text found
The words of two or more letters visible in the image, in reading order, one per line, at most 40 lines; mark each \
misspelled, garbled, cut-off or non-word item with [!]. Do not list single letters or logo glyphs inside icons or \
tiles, and never list a repeated item twice: if there are many, say so in one line (for example "about 60 tiles carry \
single letters or pseudo-logos [!]").
## <dimension name>
One section per dimension above, in that order: the concrete problems found, each with its location, and what it should be instead. Write "none found" only after checking every region.
## Most serious defects
The problems that matter most, worst first, each concrete and fixable.{scores_section}
"""


INSPECTOR_ROLE = (
    "You are the inspector for a strict infographic review. The image has already FAILED the review, and an artist "
    "will regenerate it from your report. Your job is to FIND PROBLEMS precisely, not to praise: anything you miss "
    "will be repeated in the next version."
)
REVIEWER_ROLE = (
    "You are the reviewer for a strict infographic review. The automatic scorer is unavailable, so you must score the "
    "image yourself as well as report on it. If it falls short, an artist will regenerate it from your report. Your "
    "job is to FIND PROBLEMS precisely, not to praise: anything you miss goes unpunished and will ship."
)


def _scale_text() -> str:
    """The anchored 1-5 levels of every dimension, for a reviewer that has to score without the decision model."""
    return "\n".join(
        f"{d}:\n" + "\n".join(f"  {i}: {text}" for i, text in enumerate(LEVELS[d], start=1))
        for d in RUBRIC_DIMENSIONS
    )


def vlm_prompt(prompt: str, scores: dict[str, float] | None) -> str:
    """The VLM prompt. With the failing `scores` it is the inspector: they tell it where to look hardest. Without
    them (the decision model is down) it is the reviewer, who also has to score each dimension on the strict scale."""
    dims = "\n".join(f"- {d}: {DIMENSION_FOCUS[d]}" for d in RUBRIC_DIMENSIONS)
    if scores is None:
        scores_section = (
            "\n## Scores\n"
            "Exactly one line per dimension, in the form `dimension_name: N` where N is a whole number 1-5. Pick the "
            "lowest level whose description applies; any defect you can point to caps the score; a 5 is only for an "
            "image with no defect on that dimension. The levels are:\n" + _scale_text()
        )
        return VLM_ANALYSIS_PROMPT.format(role=REVIEWER_ROLE, scores="", prompt=prompt, dimensions=dims,
                                          scores_section=scores_section)
    low = ", ".join(f"{d} ({s:.1f}/5)" for d, s in scores.items() if s < PASS_AVERAGE_SCORE)
    return VLM_ANALYSIS_PROMPT.format(
        role=INSPECTOR_ROLE, prompt=prompt, dimensions=dims, scores_section="",
        scores=f"\nThe first review scored these dimensions low, so inspect them hardest: {low}.\n" if low else "",
    )


def parse_vlm_scores(report: str) -> dict[str, float] | None:
    """The `## Scores` section of a reviewer-mode report as {dimension: 1-5}, or None unless every dimension is there."""
    _, sep, tail = report.rpartition("## Scores")
    if not sep:
        return None
    scores = {}
    for dim in RUBRIC_DIMENSIONS:
        m = re.search(rf"{dim}[\s*`_]*[:=-]+[\s*`]*([1-5](?:\.\d+)?)(?!\d)", tail, re.I)
        if not m:
            return None
        scores[dim] = float(m.group(1))
    return scores
