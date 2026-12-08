"""Code checks, per suite: no model involved, so the same output always gets the same scores.

Most scores are the share of items that pass (1.0 is best). `reason` names what failed.
"""
import json
import re
from itertools import pairwise

from opik.evaluation.metrics.score_result import ScoreResult

DEFAULT_SECTIONS = ["thesis", "cold open", "setup", "turn", "practical close", "outro"]
MAX_RANGE_LINES = 30  # the planner prompt: "more than about thirty lines is rarely right"
MIN_QUOTE_WORDS = 5   # shorter quoted bits are terms and labels, not quotations

_BRACKET = re.compile(r"\[(?!VERIFY)([^\[\]]*\bL\d+[^\[\]]*)\]")
_REF = re.compile(r"L(\d+)(?:\s*[-–—]\s*L?(\d+))?")
_QUOTE = re.compile(r'"([^"]+)"')
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_LIST_MARKER = re.compile(r"^\s*(?:[-*]|\d+\.)\s+")
_NOT_FROM_SOURCE = "not from the source"
_LEFTOVERS = ("END OF PLAN", "TODO", "TBD", "<placeholder")


def source_lines(text: str) -> list[str]:
    """The source's lines, numbered the way grep numbers them."""
    lines = text.replace("\r\n", "\n").split("\n")
    return lines[:-1] if lines and lines[-1] == "" else lines


def citations(line: str) -> list[tuple[int, int]]:
    """The (start, end) line ranges cited in one line of the plan."""
    return [(int(a), int(b or a)) for group in _BRACKET.findall(line) for a, b in _REF.findall(group)]


def _normalise(text: str) -> str:
    text = text.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    text = re.sub(r"[\"'*_`]", "", text)
    text = re.sub(r"[–—]", "-", text)
    return " ".join(text.lower().split())


def _quotes(line: str) -> list[str]:
    """The quotations in a line, each split at its ellipses, normalised."""
    line = _BRACKET.sub("", line.replace("“", '"').replace("”", '"'))
    parts = []
    for quote in _QUOTE.findall(line):
        for part in re.split(r"\.\.\.|…", quote):
            part = _normalise(part).strip(" .,;:!?")
            if len(part.split()) >= MIN_QUOTE_WORDS:
                parts.append(part)
    return parts


def _numbers(line: str) -> list[str]:
    """Figures of two or more digits, without the citations and the list marker."""
    line = _LIST_MARKER.sub("", _BRACKET.sub("", line))
    found = (n.replace(",", "") for n in _NUMBER.findall(line))
    return [n for n in found if len(n.replace(".", "")) >= 2]


def _share(name: str, passed: list[bool], failures: list[str]) -> ScoreResult | None:
    """The share of items that passed, or None when there was nothing to judge."""
    if not passed:
        return None
    reason = f"{sum(passed)}/{len(passed)}"
    if failures:
        reason += "; failed: " + " | ".join(failures[:5])
    return ScoreResult(name=name, value=sum(passed) / len(passed), reason=reason)


def _evidence_items(plan: str) -> list[str]:
    """The numbered items under each segment's "Evidence:" bullet."""
    items, inside = [], False
    for line in plan.splitlines():
        if re.match(r"^\s*-\s*Evidence\b", line):
            inside = True
        elif inside and re.match(r"^\s+\d+\.\s", line):
            items.append(line.strip())
        elif inside and re.match(r"^(-\s|#)", line):
            inside = False
    return items


def plan_scores(plan: str, source: list[str], case: dict) -> list[ScoreResult]:
    """Every code check of one plan. `case` gives the format's expected sections and segment count."""
    sections = case.get("required_sections") or DEFAULT_SECTIONS
    low, high = case.get("min_segments", 4), case.get("max_segments", 6)

    in_range, narrow, non_blank, quoted, numbered = [], [], [], [], []
    bad_range, bad_wide, bad_blank, bad_quote, bad_number = [], [], [], [], []
    for line in plan.splitlines():
        cited = citations(line)
        if not cited:
            continue
        passages = []
        for start, end in cited:
            valid = 1 <= start <= end <= len(source)
            in_range.append(valid)
            if not valid:
                bad_range.append(f"L{start}-{end}")
                continue
            passage = " ".join(source[start - 1:end])
            passages.append(passage)
            narrow.append(end - start + 1 <= MAX_RANGE_LINES)
            if not narrow[-1]:
                bad_wide.append(f"L{start}-{end}")
            non_blank.append(bool(passage.strip()))
            if not non_blank[-1]:
                bad_blank.append(f"L{start}-{end}")
        text = _normalise(" ".join(passages))
        for quote in _quotes(line):
            quoted.append(quote in text)
            if not quoted[-1]:
                bad_quote.append(quote[:80])
        plain = text.replace(",", "")
        for number in _numbers(line):
            numbered.append(number in plain)
            if not numbered[-1]:
                bad_number.append(number)

    evidence = _evidence_items(plan)
    uncited = [item for item in evidence if not citations(item) and _NOT_FROM_SOURCE not in item.lower()]

    headings = [line.lower() for line in plan.splitlines() if line.startswith("#")]
    missing = [s for s in sections if not any(s in h for h in headings)]
    segments = re.split(r"(?m)^###\s+Segment\b", plan)[1:]
    parts = ("Core idea", "Evidence", "Host opening question", "Closing takeaway")
    complete = [all(p in seg for p in parts) for seg in segments]
    leftovers = [mark for mark in _LEFTOVERS if mark in plan]

    scores = [
        ScoreResult(name="plan_written", value=float(bool(plan.strip()))),
        ScoreResult(name="sections_present", value=1 - len(missing) / len(sections), reason=f"missing: {missing}"),
        ScoreResult(name="segment_count_ok", value=float(low <= len(segments) <= high),
                    reason=f"{len(segments)} segments, expected {low}-{high}"),
        ScoreResult(name="no_leftovers", value=float(bool(plan.strip()) and not leftovers), reason=f"found: {leftovers}"),
        # A plan with no citations at all is a failed check, not one that does not apply.
        _share("citations_in_range", in_range, bad_range) or ScoreResult(name="citations_in_range", value=0.0, reason="no citations"),
        _share("citations_narrow", narrow, bad_wide),
        _share("citations_non_blank", non_blank, bad_blank),
        _share("quotes_on_cited_lines", quoted, bad_quote),
        _share("numbers_on_cited_lines", numbered, bad_number),
        _share("evidence_cited", [item not in uncited for item in evidence], [i[:80] for i in uncited]),
        _share("segment_layout", complete, []),
    ]
    return [s for s in scores if s is not None]


# --- shared by the other suites ---------------------------------------------------------------

# Words only someone with a past of their own would say. The expert persona is anonymous.
_EXPERIENCE = re.compile(
    r"(?i)\b(in my (practice|work|career|lab|company|experience|years)|my (own )?(clients?|company|firm|team|lab)\b"
    r"|when I (was|ran|worked|started|led|built)|I(?:'|’)ve (seen|built|worked|spent|run|hired)"
    r"|I (ran|built|founded|led) (a|an|the|my)\b)"
)
_SPEAKER = re.compile(r"(?m)^\*\*([^*\n]+?):\*\*")


def _flag(name: str, ok: bool, reason: str = "") -> ScoreResult:
    return ScoreResult(name=name, value=float(ok), reason=reason[:500])


def _whole(source: list[str]) -> str:
    return _normalise(" ".join(source).replace("\\", ""))


def _source_scores(text: str, source: list[str]) -> list[ScoreResult]:
    """Whether the quotations and figures of a text are anywhere in the source."""
    whole = _whole(source)
    quotes = [q for line in text.splitlines() for q in _quotes(line)]
    numbers = [n for line in text.splitlines() for n in _numbers(line)]
    plain = whole.replace(",", "")
    results = [
        _share("quotes_in_source", [q in whole for q in quotes], [q[:80] for q in quotes if q not in whole]),
        _share("numbers_in_source", [n in plain for n in numbers], [n for n in numbers if n not in plain]),
    ]
    return [r for r in results if r is not None]


def _missing_headings(text: str, wanted: list[str]) -> list[str]:
    headings = [line.lower() for line in text.splitlines() if line.startswith("#")]
    return [s for s in wanted if not any(s.lower() in h for h in headings)]


def _sections(text: str, wanted: list[str]) -> ScoreResult:
    missing = _missing_headings(text, wanted)
    value = 1 - len(missing) / len(wanted)
    return ScoreResult(name="sections_present", value=value, reason=f"missing: {missing}")


def _word_limits(text: str, case: dict) -> list[ScoreResult]:
    words = len(text.split())
    results = [ScoreResult(name="words", value=float(words))]
    low, high = case.get("min_words", 0), case.get("max_words")
    if low or high:
        results.append(_flag("length_ok", low <= words <= (high or words), f"{words} words, expected {low}-{high or 'any'}"))
    return results


# --- expert builder ---------------------------------------------------------------------------

PERSONA_SECTIONS = ["expertise", "core arguments", "voice", "signature material", "pushback"]


def persona_scores(persona: str, source: list[str], case: dict) -> list[ScoreResult]:
    head = re.split(r"(?im)^#+.*core arguments", persona)[0]  # the title and the expertise section
    identity = re.findall(r"(?i)\*\*(?:name|title|credentials|background|biography)\b|\bDr\.\s+[A-Z]\w+|\bPhD\b", head)
    # A line that forbids such wording ("never say 'in my practice'") is not a claim.
    claims = [line.strip()[:80] for line in persona.splitlines()
              if _EXPERIENCE.search(line) and not re.search(r"(?i)\b(never|no)\b", line)]
    cited = [r for line in persona.splitlines() for r in citations(line)]
    in_range = [1 <= a <= b <= len(source) for a, b in cited]
    results = [
        _flag("persona_written", bool(persona.strip())),
        _sections(persona, PERSONA_SECTIONS),
        _flag("anonymous", bool(persona.strip()) and not identity, f"found: {identity[:5]}"),
        _flag("no_experience_claims", bool(persona.strip()) and not claims, " | ".join(claims[:5])),
        _share("citations_in_range", in_range, [f"L{a}-{b}" for (a, b), ok in zip(cited, in_range, strict=True) if not ok]),
        *_source_scores(persona, source),
        *_word_limits(persona, case),
    ]
    return [r for r in results if r is not None]


# --- script drafter ---------------------------------------------------------------------------

def turns(script: str) -> list[tuple[str, str]]:
    """(speaker, text) of every `**Speaker:**` turn."""
    parts = _SPEAKER.split(script)
    return [(name.strip(), text.strip()) for name, text in zip(parts[1::2], parts[2::2], strict=True)]


def script_scores(script: str, source: list[str], case: dict) -> list[ScoreResult]:
    spoken = turns(script)
    speakers = {name for name, _ in spoken}
    changes = [a[0] != b[0] for a, b in pairwise(spoken)]
    tagged = sum(text.startswith("[") for _, text in spoken) / len(spoken) if spoken else 0.0
    claims = [text[:80] for name, text in spoken if name == "Expert" and _EXPERIENCE.search(text)]
    results = [
        _flag("script_written", bool(spoken)),
        _flag("speakers_ok", speakers == {"Jordan", "Expert"}, f"speakers: {sorted(speakers)}"),
        _share("turns_alternate", changes, []),
        _flag("no_stray_asterisks", bool(spoken) and "*" not in _SPEAKER.sub("", script)),
        # The drafter is asked to tag about three turns in four.
        ScoreResult(name="delivery_tags", value=min(1.0, tagged / 0.75), reason=f"{tagged:.0%} of turns open with a tag"),
        _flag("no_verify_flags", bool(spoken) and "[VERIFY" not in script),
        _flag("no_experience_claims", bool(spoken) and not claims, " | ".join(claims[:5])),
        *_source_scores(script, source),
        *_word_limits(script, case),
    ]
    return [r for r in results if r is not None]


# --- script judges ----------------------------------------------------------------------------

def judge_scores(output: dict, case: dict) -> list[ScoreResult]:
    """Whether the evaluators found the errors planted in the script (or, for a clean script, raised no alarm)."""
    evaluators = output.get("evaluators", {})
    ran = [e.get("score") is not None for e in evaluators.values()]
    results = [_share("evaluators_ran", ran, [name for name, e in evaluators.items() if e.get("score") is None])]
    planted = case.get("planted") or []
    caught: dict[str, list[bool]] = {}
    missed = []
    for plant in planted:
        findings = json.dumps(evaluators.get(plant["evaluator"], {}).get("findings", []), ensure_ascii=False).lower()
        found = any(marker.lower() in findings for marker in plant["markers"])
        caught.setdefault(plant["evaluator"], []).append(found)
        if not found:
            missed.append(plant["id"])
    results.append(_share("planted_caught", [ok for group in caught.values() for ok in group], missed))
    results += [_share(f"{name}_caught", group, []) for name, group in caught.items()]
    if not planted and evaluators.get("fidelity", {}).get("score") is not None:  # a judge that did not run is not quiet
        alarms = [f.get("issue", "")[:80] for f in evaluators.get("fidelity", {}).get("findings", [])
                  if f.get("severity") == "high"]
        results.append(_flag("no_false_alarms", not alarms, " | ".join(alarms)))
    if "expect_revision" in case:
        asked = output.get("decision") == "needs_revision"
        results.append(_flag("decision_correct", asked == case["expect_revision"], f"decision: {output.get('decision')}"))
    return [r for r in results if r is not None]


# --- content director -------------------------------------------------------------------------

def decision_scores(output: dict, case: dict) -> list[ScoreResult]:
    chosen = output.get("decision", "")
    reason = f"chose '{chosen}', expected '{case['expected']}'. {output.get('feedback', '')}"
    return [_flag("decision_correct", chosen == case["expected"], reason)]


# --- report writer ----------------------------------------------------------------------------

def report_scores(report: str, source: list[str], case: dict) -> list[ScoreResult]:
    marks = re.findall(r"\[L\d+[^\]]*\]|\[\[[^\]]*\]\]", report)
    results = [
        _flag("report_written", bool(report.strip())),
        _flag("has_title", report.lstrip().startswith("# ")),
        _flag("no_internal_marks", bool(report.strip()) and not marks, f"found: {marks[:5]}"),
        *([_sections(report, case["required_sections"])] if case.get("required_sections") else []),
        *_source_scores(report, source),
        *_word_limits(report, case),
    ]
    return results


# --- QA chat ----------------------------------------------------------------------------------

_DECLINES = re.compile(
    r"(?i)(\b(not|no|nothing|never)\b|n't|n’t).{0,80}\b(cover|mention|say|discuss|state|includ|contain|address|find|found|"
    r"provide|information|detail|talk)"
)


def qa_scores(output: dict, case: dict) -> list[ScoreResult]:
    answer = output.get("answer", "")
    lowered = answer.lower().replace(",", "")
    facts = case.get("facts") or []  # each fact is a list of accepted wordings
    found = [any(w.lower().replace(",", "") in lowered for w in wordings) for wordings in facts]
    cited, retrieved = output.get("cited", []), set(output.get("retrieved", []))
    results = [
        _flag("answered", bool(answer.strip())),
        _share("facts_found", found, [wordings[0] for wordings, ok in zip(facts, found, strict=True) if not ok]),
        _share("citations_resolve", [ref in retrieved for ref in cited], [ref for ref in cited if ref not in retrieved]),
        _flag("answer_cites", bool(cited)) if case.get("answerable", True)
        else _flag("declines", bool(_DECLINES.search(answer)), answer[:300]),
        ScoreResult(name="grounding_send_backs", value=float(output.get("send_backs", 0))),
    ]
    return [r for r in results if r is not None]


# --- infographic ------------------------------------------------------------------------------

def _lettering(text: str) -> str:
    """Text for matching what was drawn: case, punctuation, line breaks and thousands separators do not count."""
    text = re.sub(r"(?<=\d),(?=\d{3})", "", text.lower())
    return " " + " ".join(re.sub(r"[^\w%$.]+|\.(?!\d)", " ", text).split()) + " "


def _brief_text(brief: dict) -> str:
    sections = [part for s in brief.get("sections", []) for part in (s["label"], s["value"], s.get("detail", ""))]
    return "\n".join([brief.get("title", ""), brief.get("summary", ""), *sections])


def _facts(name: str, text: str, case: dict) -> ScoreResult | None:
    """The share of the case's facts that appear in the text, each in any of its accepted wordings."""
    facts, plain = case.get("facts") or [], _lettering(text)
    found = [any(_lettering(w).strip() in plain for w in wordings) for wordings in facts]
    return _share(name, found, [wordings[0] for wordings, ok in zip(facts, found, strict=True) if not ok])


def infographic_scores(output: dict, source: list[str], case: dict) -> list[ScoreResult]:
    """The brief against the source, the picture against the brief, and the workflow's own review of itself."""
    brief, review = output.get("brief") or {}, output.get("review") or {}
    size, drawn = output.get("size"), output.get("image_text", "")
    wanted_w, wanted_h = (int(n) for n in case["aspect_ratio"].split(":"))
    shape_ok = bool(size) and abs(size[0] / size[1] / (wanted_w / wanted_h) - 1) <= 0.05
    results = [
        _flag("image_written", output.get("image_written", False)),
        _flag("shape_ok", shape_ok, f"size {size}, asked for {case['aspect_ratio']}"),
        _facts("facts_found", _brief_text(brief), case),
        *_source_scores(_brief_text(brief), source),
    ]
    if drawn:  # without a reading of the image there is nothing to say about its text
        wanted = [brief.get("title", "")] + [s[k] for s in brief.get("sections", []) for k in ("label", "value")]
        wanted = [w for w in wanted if _lettering(w).strip()]
        plain = _lettering(drawn)
        present = [_lettering(w) in plain for w in wanted]
        known = _lettering(_brief_text(brief))
        numbers = [n.replace(",", "") for n in _NUMBER.findall(drawn)]
        numbers = [n for n in numbers if len(n.replace(".", "")) >= 2]
        results += [
            _share("brief_text_drawn", present, [w for w, ok in zip(wanted, present, strict=True) if not ok]),
            _share("drawn_numbers_in_brief", [n in known for n in numbers], [n for n in numbers if n not in known]),
            _facts("facts_drawn", drawn, case),
        ]
    results.append(_flag("reviewed", review.get("reviewed", False)))
    if review.get("reviewed"):
        results += [
            _flag("critic_passed", bool(review.get("passed")), f"scores: {review.get('scores')}"),
            ScoreResult(name="critic_average", value=float(review["average"])),
        ]
    results.append(ScoreResult(name="draws", value=float(len(output.get("passes", [])))))
    return [r for r in results if r is not None]


# --- run health -------------------------------------------------------------------------------

# How the pipeline's judges announce that they gave up and let the output through.
_FAIL_OPEN = ("[verify_artifact]", "[fidelity_evaluator]", "[structure_evaluator]", "[depth_evaluator]",
              "Grounding judge", "Integrator model failed", "Infographic critic", "Infographic decision model",
              "Infographic VLM", "Infographic prompt revision failed", "[image_reader]")


def health_scores(result: dict) -> list[ScoreResult]:
    """How the run itself went. For `cost_usd`, `minutes` and the counts, lower is better."""
    if result.get("error"):
        return [ScoreResult(name="completed", value=0.0, reason=result["error"][-500:])]
    expected = result.get("expected_model", "")
    others = [m for m in result.get("models_used", []) if not m.startswith(expected)]
    skipped = [w for w in result.get("warnings", []) if w.startswith(_FAIL_OPEN)]
    modified = result.get("modified_inputs", [])
    return [
        ScoreResult(name="completed", value=1.0),
        ScoreResult(name="inputs_unchanged", value=float(not modified), reason=f"modified: {modified}"),
        ScoreResult(name="cost_usd", value=result.get("cost_usd", 0.0)),
        ScoreResult(name="minutes", value=result.get("seconds", 0.0) / 60),
        ScoreResult(name="verify_send_backs", value=float(result.get("verify_attempts", 0))),
        ScoreResult(name="fallback_model_used", value=float(bool(others)), reason=f"also answered: {others}"),
        ScoreResult(name="judge_skipped", value=float(bool(skipped)), reason=" | ".join(skipped)[:500]),
    ]
