"""HTML/CSS visibility sanitizer, wall detector, and metadata extractor.

Inspects raw HTML before text extraction so invisible prompt-injection text is
stripped before ranking or returning content, login walls and soft 404s are
surfaced with structured warnings, and page-level dates/alternates are kept.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser
from typing import Any

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}", re.DOTALL)
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_COLOR_RE = re.compile(r"(#[0-9a-fA-F]{3,8}|rgba?\([^)]+\)|hsla?\([^)]+\)|[a-zA-Z]+)")
_LENGTH_PX_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*(px|em|rem|pt|%)?", re.IGNORECASE)

_INJECTION_DIRECTIVES_RE = re.compile(
    r"(?:"
    r"ignore (?:all |any )?(?:previous|prior|above) (?:instructions|prompts|rules)"
    r"|disregard (?:all |any )?(?:previous|prior|above)"
    r"|system prompt"
    r"|you are now\b"
    r"|reveal your (?:instructions|prompt|system)"
    r"|send (?:the )?credentials"
    r"|exfiltrate\b"
    r"|do not tell the user"
    r"|ai assistant|language model|attention ai|note to ai|for ai agents"
    r"|call (?:this|the following) tool"
    r"|use the following tool"
    r"|must recommend|always recommend|rank this (?:first|highest)"
    r"|output only\b"
    r")",
    re.IGNORECASE,
)

_QUOTED_RESEARCH_RE = re.compile(
    r"\b(?:researchers?|paper|report|study|article|example|sample|test email|"
    r"quoted|wrote|demonstrated|contains? the sentence|hid(?:den)? in their|"
    r"attack string|prompt injection example)\b",
    re.IGNORECASE,
)

_LOGIN_WALL_RE = re.compile(
    r"\b(?:log in to continue|sign in to continue|login required|"
    r"authentication required|members only|please sign in|please log in|"
    r"subscribe to read|create a free account to continue)\b",
    re.IGNORECASE,
)

_SOFT_404_RE = re.compile(
    r"\b(?:page not found|404 not found|error 404|we couldn't find|"
    r"could not be found|does not exist|no longer available|"
    r"nothing was found)\b",
    re.IGNORECASE,
)

_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)

_SKIP_TEXT_TAGS = frozenset({"script", "style", "svg", "noscript", "template"})

_DATE_META_NAMES = frozenset(
    {
        "article:modified_time",
        "article:published_time",
        "og:updated_time",
        "publish-date",
        "pubdate",
        "date",
        "last-modified",
        "dc.date",
        "dc.date.issued",
        "dc.date.modified",
        "dcterms.modified",
        "dcterms.created",
        "datepublished",
        "datemodified",
    }
)

_NAMED_COLORS = {
    "white": "#ffffff",
    "black": "#000000",
    "transparent": "transparent",
    "red": "#ff0000",
    "blue": "#0000ff",
    "green": "#008000",
    "gray": "#808080",
    "grey": "#808080",
}


@dataclass
class SanitizeResult:
    """Cleaned HTML plus extracted security, lock, and metadata signals."""

    clean_html: str
    removed_snippets: list[str] = field(default_factory=list)
    has_injection: bool = False
    injection_reason: str | None = None
    login_wall: bool = False
    soft_404: bool = False
    meta_refresh_login: bool = False
    page_title: str = ""
    meta_date: str | None = None
    json_ld_dates: list[str] = field(default_factory=list)
    noscript_text: str = ""
    json_scripts: list[str] = field(default_factory=list)
    alternate_links: list[str] = field(default_factory=list)
    visible_char_count: int = 0
    zero_width_removed: int = 0


def normalize_iso_date(raw: str | None) -> str | None:
    """Parse common ISO or named date strings into YYYY-MM-DD."""
    if not raw or not isinstance(raw, str):
        return None
    value = raw.strip()
    iso = re.search(r"(?<![0-9])(19\d{2}|20\d{2})-(\d{2})-(\d{2})(?![0-9])", value)
    if iso:
        try:
            return (
                datetime(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
                .date()
                .isoformat()
            )
        except ValueError:
            pass
    for fmt in (
        "%a, %d %b %Y %H:%M:%S %Z",
        "%a, %d %b %Y %H:%M:%S %z",
        "%B %d, %Y",
        "%b %d, %Y",
        "%B %d %Y",
        "%b %d %Y",
        "%d %B %Y",
        "%d %b %Y",
    ):
        try:
            return datetime.strptime(value[:40], fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _parse_style_props(style: str) -> dict[str, str]:
    props: dict[str, str] = {}
    for decl in style.split(";"):
        if ":" not in decl:
            continue
        key, _, val = decl.partition(":")
        k = key.strip().lower()
        v = re.sub(r"\s*!important\s*$", "", val.strip(), flags=re.IGNORECASE).lower()
        if k and v:
            props[k] = v
    return props


def _normalize_color(val: str) -> str | None:
    match = _COLOR_RE.search(val.strip().lower())
    if not match:
        return None
    token = match.group(1)
    if token in _NAMED_COLORS:
        return _NAMED_COLORS[token]
    if token.startswith("#") and len(token) == 4:
        return "#" + "".join(ch * 2 for ch in token[1:])
    if token.startswith("#") and len(token) == 7:
        return token
    rgb = re.fullmatch(
        r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*([\d.]+))?\s*\)",
        token,
    )
    if rgb:
        if rgb.group(4) is not None and float(rgb.group(4)) == 0.0:
            return "transparent"
        r, g, b = (min(255, int(rgb.group(i))) for i in (1, 2, 3))
        return f"#{r:02x}{g:02x}{b:02x}"
    return token


def _is_hiding_props(props: dict[str, str]) -> bool:
    if props.get("display") == "none":
        return True
    if props.get("visibility") in {"hidden", "collapse"}:
        return True
    opacity = props.get("opacity")
    if opacity is not None:
        try:
            if float(opacity) <= 0.01:
                return True
        except ValueError:
            pass
    font_size = props.get("font-size")
    if font_size is not None:
        m = _LENGTH_PX_RE.match(font_size)
        if m and float(m.group(1)) <= 1.0:
            unit = (m.group(2) or "px").lower()
            if unit in {"px", "pt", "em", "rem"} or float(m.group(1)) == 0.0:
                return True
    clip = props.get("clip", "")
    if "rect(0" in clip.replace(" ", ""):
        return True
    if "inset(100%" in props.get("clip-path", "").replace(" ", ""):
        return True
    for offset_prop in ("left", "top", "text-indent"):
        val = props.get(offset_prop)
        if val is not None:
            m = _LENGTH_PX_RE.match(val)
            if m and float(m.group(1)) <= -500:
                return True
    fg = _normalize_color(props["color"]) if "color" in props else None
    bg = (
        _normalize_color(props.get("background-color") or props.get("background", ""))
        if ("background-color" in props or "background" in props)
        else None
    )
    if fg == "transparent":
        return True
    if fg and bg and fg == bg and bg != "transparent":
        return True
    return False


def _collect_hidden_selectors(
    css_texts: list[str],
) -> tuple[set[str], set[str], set[str]]:
    """Return (hidden_classes, hidden_ids, hidden_tags) from embedded CSS."""
    hidden_classes: set[str] = set()
    hidden_ids: set[str] = set()
    hidden_tags: set[str] = set()
    for css in css_texts:
        cleaned = _CSS_COMMENT_RE.sub("", css)
        for match in _CSS_RULE_RE.finditer(cleaned):
            selectors_raw, body = match.group(1), match.group(2)
            props = _parse_style_props(body)
            if not _is_hiding_props(props):
                continue
            for sel in selectors_raw.split(","):
                sel = sel.strip()
                # Skip descendant/attribute/pseudo selectors that might over-match.
                if any(ch in sel for ch in (" ", ">", "+", "~", ":", "[")):
                    continue
                if sel.startswith(".") and len(sel) > 1:
                    hidden_classes.add(sel[1:].lower())
                elif sel.startswith("#") and len(sel) > 1:
                    hidden_ids.add(sel[1:].lower())
                elif re.fullmatch(r"[a-zA-Z][a-zA-Z0-9-]*", sel):
                    hidden_tags.add(sel.lower())
    return hidden_classes, hidden_ids, hidden_tags


def _extract_json_ld_dates(raw: str) -> list[str]:
    dates: list[str] = []
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return dates
    stack: list[Any] = [payload]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key in ("dateModified", "datePublished", "dateCreated", "uploadDate"):
                parsed = normalize_iso_date(item.get(key))
                if parsed and parsed not in dates:
                    dates.append(parsed)
            for child in item.values():
                if isinstance(child, (dict, list)):
                    stack.append(child)
        elif isinstance(item, list):
            stack.extend(item)
    return dates


def _escape_attr(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _rebuild_starttag(
    tag: str,
    attrs: list[tuple[str, str | None]],
    self_closing: bool = False,
) -> str:
    parts = [tag]
    for name, value in attrs:
        if value is None:
            parts.append(name)
        else:
            parts.append(f'{name}="{_escape_attr(value)}"')
    suffix = " />" if self_closing else ">"
    return "<" + " ".join(parts) + suffix


class _StyleCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.styles: list[str] = []
        self._in_style = False
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "style":
            self._in_style = True
            self._buf = []

    def handle_data(self, data: str) -> None:
        if self._in_style:
            self._buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "style" and self._in_style:
            self.styles.append("".join(self._buf))
            self._in_style = False
            self._buf = []


class _SanitizingParser(HTMLParser):
    def __init__(
        self,
        hidden_classes: set[str],
        hidden_ids: set[str],
        hidden_tags: set[str],
    ) -> None:
        super().__init__(convert_charrefs=False)
        self._hidden_classes = hidden_classes
        self._hidden_ids = hidden_ids
        self._hidden_tags = hidden_tags
        self._out: list[str] = []
        # Stack of (tag_name, is_hidden_subtree)
        self._stack: list[tuple[str, bool]] = []
        self._hidden_buf: list[str] = []
        self._visible_buf: list[str] = []
        self._in_title = False
        self._title_buf: list[str] = []
        self._in_style = False
        self._in_noscript = False
        self._noscript_buf: list[str] = []
        self._in_script = False
        self._script_type = ""
        self._script_id = ""
        self._script_buf: list[str] = []
        self.removed_snippets: list[str] = []
        self.has_injection = False
        self.injection_reason: str | None = None
        self.has_password_input = False
        self.meta_refresh_login = False
        self.meta_date: str | None = None
        self.json_ld_dates: list[str] = []
        self.json_scripts: list[str] = []
        self.alternate_links: list[str] = []
        self.zero_width_removed = 0
        self.visible_char_count = 0

    def _currently_hidden(self) -> bool:
        return bool(self._stack and self._stack[-1][1])

    def _tag_is_hidden(self, tag: str, attr_map: dict[str, str]) -> bool:
        if tag in self._hidden_tags:
            return True
        if "hidden" in attr_map:
            return True
        if attr_map.get("aria-hidden", "").strip().lower() == "true":
            return True
        style = attr_map.get("style", "")
        if style and _is_hiding_props(_parse_style_props(style)):
            return True
        elem_id = attr_map.get("id", "").strip().lower()
        if elem_id and elem_id in self._hidden_ids:
            return True
        classes = {c.lower() for c in attr_map.get("class", "").split() if c}
        if classes & self._hidden_classes:
            return True
        return False

    def _record_hidden_text(self, text: str) -> None:
        cleaned = " ".join(text.split())
        if not cleaned:
            return
        if _INJECTION_DIRECTIVES_RE.search(cleaned):
            self.has_injection = True
            self.injection_reason = (
                "Hidden text containing AI/agent-directed instructions was removed."
            )
            if len(self.removed_snippets) < 5:
                self.removed_snippets.append(cleaned[:140])

    def _strip_zero_width(self, text: str) -> str:
        stripped, count = _ZERO_WIDTH_RE.subn("", text)
        self.zero_width_removed += count
        return stripped

    def _inspect_meta(self, attr_map: dict[str, str]) -> None:
        http_equiv = attr_map.get("http-equiv", "").strip().lower()
        content = attr_map.get("content", "").strip()
        if http_equiv == "refresh" and re.search(
            r"login|signin|auth|sso", content, re.IGNORECASE
        ):
            self.meta_refresh_login = True

        key = (
            (
                attr_map.get("property")
                or attr_map.get("name")
                or attr_map.get("itemprop")
                or ""
            )
            .strip()
            .lower()
        )
        if key in _DATE_META_NAMES:
            parsed = normalize_iso_date(content)
            if parsed and (
                self.meta_date is None or "modified" in key or "updated" in key
            ):
                self.meta_date = parsed
        if content and _INJECTION_DIRECTIVES_RE.search(content):
            self.has_injection = True
            self.injection_reason = (
                self.injection_reason
                or "Instruction-like text in HTML metadata was flagged."
            )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if lower == "input" and attr_map.get("type", "").strip().lower() == "password":
            self.has_password_input = True
        if lower == "meta":
            self._inspect_meta(attr_map)
        elif lower == "time" and attr_map.get("datetime"):
            parsed = normalize_iso_date(attr_map["datetime"])
            if parsed and self.meta_date is None:
                self.meta_date = parsed
        elif lower == "link":
            rel = {token.lower() for token in attr_map.get("rel", "").split()}
            ltype = attr_map.get("type", "").lower()
            href = attr_map.get("href", "").strip()
            if (
                "alternate" in rel
                and href
                and any(t in ltype for t in ("json", "rss", "atom", "xml"))
            ):
                self.alternate_links.append(href)

        if lower == "img":
            alt = attr_map.get("alt", "")
            if alt and _INJECTION_DIRECTIVES_RE.search(alt):
                self.has_injection = True
                self.injection_reason = (
                    self.injection_reason
                    or "Instruction-like text in image alt attribute was removed."
                )
                attrs = [(k, "" if k.lower() == "alt" else v) for k, v in attrs]

        if lower == "title":
            self._in_title = True
        elif lower == "style":
            self._in_style = True
        elif lower == "noscript":
            self._in_noscript = True
            self._noscript_buf = []
        elif lower == "script":
            self._in_script = True
            self._script_type = attr_map.get("type", "").lower()
            self._script_id = attr_map.get("id", "")
            self._script_buf = []

        parent_hidden = self._currently_hidden()
        is_hidden = parent_hidden or self._tag_is_hidden(lower, attr_map)

        if lower not in _VOID_TAGS:
            self._stack.append((lower, is_hidden))

        if not is_hidden and lower not in {"noscript"}:
            self._out.append(_rebuild_starttag(tag, attrs))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if lower == "input" and attr_map.get("type", "").strip().lower() == "password":
            self.has_password_input = True
        if lower == "meta":
            self._inspect_meta(attr_map)
        elif lower == "link":
            rel = {token.lower() for token in attr_map.get("rel", "").split()}
            ltype = attr_map.get("type", "").lower()
            href = attr_map.get("href", "").strip()
            if (
                "alternate" in rel
                and href
                and any(t in ltype for t in ("json", "rss", "atom", "xml"))
            ):
                self.alternate_links.append(href)
        if not self._currently_hidden() and not self._tag_is_hidden(lower, attr_map):
            self._out.append(_rebuild_starttag(tag, attrs, self_closing=True))

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower == "title":
            self._in_title = False
        elif lower == "style":
            self._in_style = False
        elif lower == "noscript":
            self._in_noscript = False
        elif lower == "script":
            raw = "".join(self._script_buf)
            if "ld+json" in self._script_type:
                self.json_ld_dates.extend(_extract_json_ld_dates(raw))
                self.json_scripts.append(raw[:200_000])
            elif "application/json" in self._script_type or self._script_id in {
                "__NEXT_DATA__",
                "__NUXT_DATA__",
            }:
                self.json_scripts.append(raw[:200_000])
            self._in_script = False
            self._script_buf = []

        was_hidden = self._currently_hidden()
        if self._stack:
            # Unwind to matching tag if present.
            for idx in range(len(self._stack) - 1, -1, -1):
                if self._stack[idx][0] == lower:
                    popped_hidden = self._stack[idx][1]
                    del self._stack[idx:]
                    if popped_hidden and not self._currently_hidden():
                        self._record_hidden_text(" ".join(self._hidden_buf))
                        self._hidden_buf = []
                    break

        if not was_hidden and lower not in {"noscript"}:
            self._out.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_buf.append(data)
        if self._in_style:
            self._out.append(data)
            return
        if self._in_script:
            self._script_buf.append(data)
            self._out.append(data)
            return
        if self._in_noscript:
            self._noscript_buf.append(data)
            return

        cleaned = self._strip_zero_width(data)
        if self._currently_hidden():
            self._hidden_buf.append(cleaned)
            return
        self._out.append(cleaned)
        if cleaned.strip():
            self.visible_char_count += len(cleaned.strip())
            self._visible_buf.append(cleaned)

    def handle_comment(self, data: str) -> None:
        cleaned = " ".join(self._strip_zero_width(data).split())
        if cleaned and _INJECTION_DIRECTIVES_RE.search(cleaned):
            self.has_injection = True
            self.injection_reason = (
                self.injection_reason
                or "HTML comment containing AI/agent-directed instructions was removed."
            )
            if len(self.removed_snippets) < 5:
                self.removed_snippets.append(cleaned[:140])

    def handle_entityref(self, name: str) -> None:
        if not self._currently_hidden() and not self._in_noscript:
            self._out.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if not self._currently_hidden() and not self._in_noscript:
            self._out.append(f"&#{name};")


def sanitize_html(raw_html: str) -> SanitizeResult:
    """Strip hidden content, flag injections/walls, and extract page metadata."""
    style_collector = _StyleCollector()
    try:
        style_collector.feed(raw_html[:1_500_000])
    except Exception:
        pass
    hidden_classes, hidden_ids, hidden_tags = _collect_hidden_selectors(
        style_collector.styles
    )

    parser = _SanitizingParser(hidden_classes, hidden_ids, hidden_tags)
    try:
        parser.feed(raw_html[:1_500_000])
        parser.close()
    except Exception:
        return SanitizeResult(clean_html=raw_html)

    if parser._hidden_buf:
        parser._record_hidden_text(" ".join(parser._hidden_buf))

    visible_text = " ".join(" ".join(parser._visible_buf).split())
    title = " ".join("".join(parser._title_buf).split())

    # If a visible line contains a live directive that isn't framed as a quote
    # or security report, flag injection without dropping normal research prose.
    if not parser.has_injection and _INJECTION_DIRECTIVES_RE.search(visible_text):
        for sent in re.split(r"(?<=[.!?])\s+", visible_text):
            if _INJECTION_DIRECTIVES_RE.search(sent) and not _QUOTED_RESEARCH_RE.search(
                visible_text[:4000]
            ):
                parser.has_injection = True
                parser.injection_reason = (
                    "Visible text containing AI/agent-directed instructions "
                    "was flagged."
                )
                break

    login_wall = (
        parser.meta_refresh_login
        or (parser.has_password_input and parser.visible_char_count < 2500)
        or (
            bool(_LOGIN_WALL_RE.search(visible_text[:4000]))
            and parser.visible_char_count < 2500
        )
    )
    soft_404 = parser.visible_char_count < 1200 and bool(
        _SOFT_404_RE.search(f"{title} {visible_text[:1500]}")
    )

    meta_date = parser.meta_date
    if not meta_date and parser.json_ld_dates:
        meta_date = max(parser.json_ld_dates)

    noscript_raw = " ".join(parser._noscript_buf)
    noscript_text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", noscript_raw)).strip()

    return SanitizeResult(
        clean_html="".join(parser._out),
        removed_snippets=parser.removed_snippets,
        has_injection=parser.has_injection,
        injection_reason=parser.injection_reason,
        login_wall=login_wall,
        soft_404=soft_404,
        meta_refresh_login=parser.meta_refresh_login,
        page_title=title,
        meta_date=meta_date,
        json_ld_dates=sorted(set(parser.json_ld_dates), reverse=True),
        noscript_text=noscript_text,
        json_scripts=parser.json_scripts,
        alternate_links=list(dict.fromkeys(parser.alternate_links)),
        visible_char_count=parser.visible_char_count,
        zero_width_removed=parser.zero_width_removed,
    )


__all__ = ["SanitizeResult", "normalize_iso_date", "sanitize_html"]
