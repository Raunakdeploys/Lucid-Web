"""Structured content slices for /inspect and /open."""

from __future__ import annotations

import hashlib
import re
import textwrap
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser

from lucidfetch.security import is_prompt_injection

MAX_SECTION_CHARS = 4_000


@dataclass
class Slice:
    """One retrievable section, table or chart."""

    slice_id: str
    kind: str
    title: str
    tokens: int
    content: str
    date: str | None = None

    def outline(self) -> dict[str, object]:
        return {
            "slice_id": self.slice_id,
            "kind": self.kind,
            "title": self.title,
            "tokens": self.tokens,
        }


def token_count(text: str) -> int:
    """Approximate the contract token count without a model tokenizer."""
    return max(1, len(text) // 4)


def make_slice_id(url: str, kind: str, title: str, ordinal: int) -> str:
    digest = hashlib.sha256(
        f"{url}|{kind}|{title}|{ordinal}".encode()
    ).hexdigest()[:16]
    return f"{kind}-{digest}"


def extract_temporal_hint(text: str) -> str | None:
    """Extract a labeled source date, never an arbitrary date in body text."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not re.search(
            r"\b(?:published|publication date|date published|posted on|"
            r"last updated|modified on|date modified)\b",
            line,
            re.IGNORECASE,
        ):
            continue
        candidate = line
        if not re.search(r"\b20\d{2}\b", candidate) and index + 1 < len(lines):
            candidate = f"{candidate} {lines[index + 1]}"

        iso_match = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", candidate)
        if iso_match:
            try:
                return datetime.strptime(
                    iso_match.group(1), "%Y-%m-%d"
                ).date().isoformat()
            except ValueError:
                continue

        named_match = re.search(
            r"\b([A-Z][a-z]+)\s+(\d{1,2}),?\s+(20\d{2})\b",
            candidate,
        )
        if named_match:
            for date_format in ("%B %d %Y", "%b %d %Y"):
                try:
                    value = datetime.strptime(
                        " ".join(named_match.groups()), date_format
                    )
                    return value.date().isoformat()
                except ValueError:
                    continue
    return None


class _DOMTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tables: list[str] = []
        self._current: list[str] | None = None
        self._row: list[str] = []
        self._cell: list[str] = []
        self._in_cell = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag == "table":
            self._current = []
            self._row = []
            self._cell = []
            self._in_cell = False
        elif tag == "tr" and self._current is not None:
            self._row = []
        elif tag in {"th", "td"} and self._current is not None:
            self._cell = []
            self._in_cell = True

    def handle_data(self, data: str) -> None:
        if self._current is not None and self._in_cell:
            value = data.strip()
            if value:
                self._cell.append(value)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"td", "th"} and self._current is not None:
            if self._in_cell:
                cell_text = " ".join(self._cell).strip()
                if cell_text or self._row:
                    self._row.append(cell_text)
                self._cell = []
                self._in_cell = False
        elif tag == "tr" and self._current is not None:
            if any(self._row):
                self._current.append(" | ".join(self._row))
            self._row = []
        elif tag == "table" and self._current is not None:
            if any(self._row):
                self._current.append(" | ".join(self._row))
                self._row = []
            rendered = "\n".join(self._current)
            if rendered:
                self.tables.append(rendered)
            self._current = None
            self._in_cell = False


def build_slices(url: str, text: str, raw_html: str = "") -> list[Slice]:
    """Create section slices and lightweight table/chart slices."""
    slices: list[Slice] = []
    current_title = "Page"
    current_lines: list[str] = []
    ordinal = 0
    table_index = 0

    def flush_section() -> None:
        nonlocal ordinal, current_lines
        content = "\n".join(current_lines).strip()
        if content:
            parts: list[str] = []
            current_part = ""
            for paragraph in re.split(r"\n\s*\n", content):
                if len(paragraph) > MAX_SECTION_CHARS:
                    if current_part:
                        parts.append(current_part)
                        current_part = ""
                    parts.extend(
                        textwrap.wrap(
                            paragraph,
                            width=MAX_SECTION_CHARS,
                            break_long_words=False,
                            break_on_hyphens=False,
                        )
                    )
                    continue
                if (
                    current_part
                    and len(current_part) + len(paragraph) + 2
                    > MAX_SECTION_CHARS
                ):
                    parts.append(current_part)
                    current_part = paragraph
                else:
                    current_part = (
                        f"{current_part}\n\n{paragraph}"
                        if current_part
                        else paragraph
                    )
            if current_part:
                parts.append(current_part)

            for part_index, part in enumerate(parts, start=1):
                ordinal += 1
                title = (
                    current_title
                    if len(parts) == 1
                    else f"{current_title} - Excerpt {part_index}"
                )
                slices.append(
                    Slice(
                        make_slice_id(url, "section", title, ordinal),
                        "section",
                        title[:160],
                        token_count(part),
                        part,
                        extract_temporal_hint(part),
                    )
                )
        current_lines = []

    def add_table(table: str) -> None:
        nonlocal ordinal, table_index
        table_index += 1
        ordinal += 1
        title = f"{current_title} - Table {table_index}"
        slices.append(
            Slice(
                make_slice_id(url, "table", title, ordinal),
                "table",
                title,
                token_count(table),
                table,
                extract_temporal_hint(table),
            )
        )

    lines = text.splitlines()
    line_index = 0
    while line_index < len(lines):
        line = lines[line_index]
        if re.match(r"^\s*\|.*\|\s*$", line):
            table_lines = []
            while (
                line_index < len(lines)
                and re.match(r"^\s*\|.*\|\s*$", lines[line_index])
            ):
                table_lines.append(lines[line_index].strip())
                line_index += 1
            if len(table_lines) >= 2:
                flush_section()
                add_table("\n".join(table_lines))
                continue
            current_lines.extend(table_lines)
            continue

        heading = re.match(r"^#{1,6}\s+(.+)$", line)
        if heading:
            flush_section()
            current_title = heading.group(1).strip()[:160]
        else:
            if line.strip():
                current_lines.append(line.rstrip())
            elif current_lines and current_lines[-1] != "":
                current_lines.append("")
        line_index += 1

    flush_section()

    if raw_html:
        parser = _DOMTableParser()
        try:
            parser.feed(raw_html)
        except Exception:
            parser.tables = []
        existing_tables = {item.content for item in slices if item.kind == "table"}
        for table in parser.tables:
            if table not in existing_tables:
                add_table(table)
                existing_tables.add(table)

    chart_markers = [
        match.group(1).strip()
        for match in re.finditer(
            r"(?im)^\s*(?:chart|graph|figure|plot)\s*[:\-]\s*(.+)$",
            text,
        )
    ]
    chart_markers.extend(
        match.group(1).strip()
        for match in re.finditer(
            r"!\[([^\]]*(?:chart|graph|figure|plot)[^\]]*)\]\([^)]+\)",
            text,
            re.IGNORECASE,
        )
    )
    for index, title in enumerate(chart_markers[:20], start=1):
        ordinal += 1
        title = title.strip()[:160] or f"Chart {index}"
        slices.append(
            Slice(
                make_slice_id(url, "chart", title, ordinal),
                "chart",
                title,
                token_count(title),
                title,
                extract_temporal_hint(title),
            )
        )

    if len(slices) <= 200:
        return slices
    non_sections = [i for i, s in enumerate(slices) if s.kind != "section"]
    keep_indices = set(non_sections[:200])
    remaining = 200 - len(keep_indices)
    if remaining > 0:
        for i, s in enumerate(slices):
            if s.kind == "section":
                keep_indices.add(i)
                remaining -= 1
                if remaining == 0:
                    break
    return [s for i, s in enumerate(slices) if i in keep_indices]


def has_injection_warning(slices: list[Slice]) -> bool:
    return any(is_prompt_injection(item.content) for item in slices)

