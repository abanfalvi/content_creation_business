from dataclasses import dataclass

import regex  # not `re`: it can give up on a pattern that backtracks without end (a model writes these)

MAX_PATTERN_CHARS = 200
MAX_CONTEXT_LINES = 5      # lines of text kept on each side of a match
PASSAGES_PER_PAGE = 8
PASSAGE_CHARS = 1_500      # the most one passage shows; a long one is cut around its first match
LINE_TIMEOUT_SECONDS = 0.5


class GrepError(ValueError):
    """A pattern the model can fix; the message tells it how."""


@dataclass(frozen=True)
class Passage:
    start: int            # first line, counted in the source's text file
    end: int              # last line
    matched: tuple[int, ...]   # the lines in it that match
    text: str


def compile_pattern(pattern: str, *, is_regex: bool, ignore_case: bool):
    """The matcher for a literal text or a regular expression."""
    if not pattern.strip():
        raise GrepError("Give a pattern to search for.")
    if len(pattern) > MAX_PATTERN_CHARS:
        raise GrepError(f"The pattern is {len(pattern)} characters; keep it under {MAX_PATTERN_CHARS}.")
    try:
        return regex.compile(pattern if is_regex else regex.escape(pattern), regex.IGNORECASE if ignore_case else 0)
    except regex.error as err:
        raise GrepError(f"The pattern is not a valid regular expression ({err}). Fix it, or search the text literally.") from err


def grep(text: str, matcher, context_lines: int = 2) -> list[Passage]:
    """The passages of `text` around the lines that match, in order. Blank lines are not counted as context, since a
    book puts one between paragraphs; matches whose surroundings touch are one passage."""
    context = max(0, min(context_lines, MAX_CONTEXT_LINES))
    numbered = [(n, line) for n, line in enumerate(text.splitlines(), start=1) if line.strip()]
    try:
        found = [(i, m) for i, (_, line) in enumerate(numbered) if (m := matcher.search(line, timeout=LINE_TIMEOUT_SECONDS))]
    except TimeoutError as err:
        raise GrepError("The pattern took too long to match. Simplify it, or search the text literally.") from err

    windows: list[list] = []  # [first index, last index, [(index, match), ...]] over the non-blank lines
    for i, m in found:
        first, last = max(0, i - context), min(len(numbered) - 1, i + context)
        if windows and first <= windows[-1][1] + 1:
            windows[-1][1] = max(windows[-1][1], last)
            windows[-1][2].append((i, m))
        else:
            windows.append([first, last, [(i, m)]])

    passages = []
    for first, last, matches in windows:
        lines = [line for _, line in numbered[first:last + 1]]
        first_hit, first_match = matches[0]
        center = sum(len(line) + 1 for line in lines[:first_hit - first]) + first_match.start()
        passages.append(Passage(
            start=numbered[first][0], end=numbered[last][0],
            matched=tuple(numbered[i][0] for i, _ in matches),
            text=_cut("\n".join(lines), center, PASSAGE_CHARS),
        ))
    return passages


def _cut(body: str, center: int, cap: int) -> str:
    """`body` kept to `cap` characters, around `center`."""
    if len(body) <= cap:
        return body
    start = max(0, min(center - cap // 2, len(body) - cap))
    end = start + cap
    return ("… " if start else "") + body[start:end] + (" …" if end < len(body) else "")
