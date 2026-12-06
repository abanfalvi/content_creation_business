"""The brief: the facts an infographic will carry, fixed before anyone designs it.

A model distils the retrieved passages into a title, a one-line summary and a few sections (label, value, detail).
The prompt writer then designs the picture from this brief alone, so what gets drawn is bounded by the caps below
instead of by how well one long prompt is followed. Lettering that is drawn is lettering that was kept short here.
"""
import json
import re
from typing import Any, TypedDict


class Section(TypedDict):
    label: str
    value: str
    detail: str


class Brief(TypedDict):
    title: str
    summary: str
    sections: list[Section]


# What the image model is asked to draw: past these a panel stops being readable and long strings are garbled.
MAX_SECTIONS = 6
MAX_LABEL_CHARS = 60
MAX_VALUE_CHARS = 80
MAX_DETAIL_CHARS = 200
MAX_TITLE_CHARS = 80
MAX_SUMMARY_CHARS = 160

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def _text(value: Any) -> str:
    return " ".join(str(value).split()) if value is not None else ""


def parse_brief(raw: str) -> Brief:
    """The brief a model returned, capped. Tolerates a code fence or a sentence around the JSON; raises ValueError
    for a reply that is not a JSON object or has no usable section (the caller may ask again)."""
    text = raw.strip()
    fenced = _FENCE.search(text)
    if fenced:
        text = fenced.group(1).strip()
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        text = text[start:end + 1]
    try:
        data = json.loads(text)
    except json.JSONDecodeError as err:
        raise ValueError(f"the brief is not valid JSON: {err}") from err
    if not isinstance(data, dict):
        raise ValueError("the brief is not a JSON object")

    sections: list[Section] = []
    for item in data.get("sections") if isinstance(data.get("sections"), list) else []:
        if not isinstance(item, dict):
            continue
        label, value = _text(item.get("label"))[:MAX_LABEL_CHARS], _text(item.get("value"))[:MAX_VALUE_CHARS]
        if label and value:  # a section with nothing to draw is dropped, not padded
            sections.append({"label": label, "value": value, "detail": _text(item.get("detail"))[:MAX_DETAIL_CHARS]})
    if not sections:
        raise ValueError("the brief has no section with a label and a value")
    return {
        "title": _text(data.get("title"))[:MAX_TITLE_CHARS],
        "summary": _text(data.get("summary"))[:MAX_SUMMARY_CHARS],
        "sections": sections[:MAX_SECTIONS],
    }
