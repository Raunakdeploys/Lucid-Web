"""Extractive selection of query-relevant sentences and table rows."""

from __future__ import annotations

import re

from lucidfetch.compress import score_lexical, split_sentences, starts_anaphoric
from lucidfetch.quality import claim_support_score

_SEPARATOR = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")


def _trim_by_size(lines: list[str], max_chars: int) -> list[str]:
    while len("\n".join(lines)) > max_chars and len(lines) > 1:
        lines.pop()
    if lines and len(lines[0]) > max_chars:
        lines[0] = lines[0][:max_chars]
    return lines


def _table_passage(
    query: str,
    title: str,
    content: str,
    max_chars: int,
) -> str | None:
    lines = content.splitlines()
    table_start = next(
        (index for index, line in enumerate(lines) if "|" in line),
        None,
    )
    if table_start is None:
        return None

    table_end = table_start
    while table_end < len(lines) and "|" in lines[table_end]:
        table_end += 1
    table_lines = lines[table_start:table_end]
    if len(table_lines) < 2:
        return None

    header_end = 1
    if len(table_lines) > 1 and _SEPARATOR.fullmatch(table_lines[1]):
        header_end = 2
    headers = table_lines[:header_end]
    rows = [
        (index, line)
        for index, line in enumerate(table_lines[header_end:], start=header_end)
        if line.strip()
    ]
    if not rows:
        return None

    scores = score_lexical(
        query,
        [f"{title} {line}" for _, line in rows],
    )
    best = max(scores, default=0.0)
    if best <= 0:
        return None

    threshold = max(0.10, best * 0.38)
    selected = [
        (score, index, line)
        for (index, line), score in zip(rows, scores)
        if score >= threshold
    ]
    selected.sort(key=lambda item: (-item[0], item[1]))
    selected = selected[:6]
    selected.sort(key=lambda item: item[1])

    prefix = [line for line in lines[:table_start] if line.strip()]
    chosen = prefix[-2:] + headers + [line for _, _, line in selected]
    return "\n".join(_trim_by_size(chosen, max_chars)).strip()


def _sentence_passage(
    query: str,
    content: str,
    max_chars: int,
) -> str:
    units = split_sentences(content)
    if not units:
        return content[:max_chars].strip()

    candidates = [
        (index, sentence)
        for index, (_, sentence) in enumerate(units)
        if "|" not in sentence
    ]
    scores = score_lexical(query, [sentence for _, sentence in candidates])
    boosted_scores = [
        base + 0.35 * claim_support_score(query, "", sentence)
        for (_, sentence), base in zip(candidates, scores)
    ]
    best = max(boosted_scores, default=0.0)
    if best <= 0:
        return content[:max_chars].strip()

    threshold = max(0.08, best * 0.42)
    scored = [
        (score, index)
        for (index, _), score in zip(candidates, boosted_scores)
        if score >= threshold
    ]
    scored.sort(key=lambda item: (-item[0], item[1]))
    selected = {index for _, index in scored[:3]}

    for index in tuple(selected):
        if index > 0 and units[index - 1][0] == units[index][0]:
            previous = units[index - 1][1]
            if starts_anaphoric(units[index][1]) or "|" in previous:
                selected.add(index - 1)
        if index + 1 < len(units) and units[index + 1][0] == units[index][0]:
            following = units[index + 1][1]
            if starts_anaphoric(following):
                selected.add(index + 1)

    chosen: list[str] = []
    for index in sorted(selected):
        sentence = units[index][1]
        if sum(len(line) + 1 for line in chosen) + len(sentence) > max_chars:
            continue
        chosen.append(sentence)
    return "\n".join(chosen) or content[:max_chars].strip()


def select_passage(
    query: str,
    title: str,
    kind: str,
    content: str,
    *,
    max_chars: int = 1_800,
) -> str:
    """Return a short verbatim extract relevant to a query.

    Sentences and table rows stay verbatim so negations, figures, units,
    dates, and qualifiers are not rewritten or silently discarded.
    """
    if not content:
        return ""
    if kind == "table":
        selected = _table_passage(query, title, content, max_chars)
        if selected:
            return selected
    return _sentence_passage(query, content, max_chars)
