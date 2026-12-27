"""Source authority, spam/evidence scoring, dates, claims, and role matching."""

from __future__ import annotations

import re
from collections.abc import Sequence
from urllib.parse import parse_qs, urlsplit

from lucidfetch.sanitizer import normalize_iso_date
from lucidfetch.slices import extract_temporal_hint

_PRIMARY_SUFFIXES = (
    "europa.eu",
    "ietf.org",
    "rfc-editor.org",
    "iana.org",
    "nist.gov",
    "w3.org",
    "who.int",
    "cdc.gov",
    "sec.gov",
    "peps.python.org",
    "docs.python.org",
    "developer.mozilla.org",
    "learn.microsoft.com",
    "developers.cloudflare.com",
    "docs.aws.amazon.com",
    "aws.amazon.com",
    "cloud.google.com",
    "postgresql.org",
    "sqlite.org",
    "go.dev",
    "ruby-lang.org",
    "docs.djangoproject.com",
    "djangoproject.com",
    "aclanthology.org",
    "law.cornell.edu",
    "supreme.justia.com",
    "courtlistener.com",
    "supremecourt.gov",
    "statcan.gc.ca",
    "census.gov",
    "olympics.com",
    "fifa.com",
)

_ESTABLISHED_SUFFIXES = (
    "github.com",
    "stackoverflow.com",
    "cloudflare.com",
    "en.wikipedia.org",
    "wikipedia.org",
    "arxiv.org",
)

_AFFILIATE_PARAMS = frozenset(
    {
        "tag",
        "aff",
        "aff_id",
        "affiliate",
        "affiliate_id",
        "clickid",
        "irclickid",
        "ref",
        "subid",
        "utm_affiliate",
    }
)

_AFFILIATE_TEXT_RE = re.compile(
    r"\b(?:affiliate link|earn a commission|paid commission|sponsored post|"
    r"we may earn|as an amazon associate|check price on amazon|"
    r"our top picks|buying guide)\b",
    re.IGNORECASE,
)

_LISTICLE_TITLE_RE = re.compile(
    r"\b(?:top\s+\d+|best\s+\d+|\d+\s+best|best\s+[a-z\s]{2,25}\s+(?:in|of|for)\s+20\d{2})\b",
    re.IGNORECASE,
)

_EVIDENCE_RE = re.compile(
    r"\b(?:we tested|our benchmark|benchmark results?|measured|methodology|"
    r"latency|throughput|p95|p99|sample size|reproduc(?:e|ible)|"
    r"per second|ops/sec|requests/sec|memory usage|cpu time)\b",
    re.IGNORECASE,
)

_OUTDATED_RE = re.compile(
    r"\b(?:superseded|repealed|no longer in effect|no longer in force|"
    r"has been suspended|was suspended|deprecated|outdated|"
    r"replaced by|withdrawn)\b",
    re.IGNORECASE,
)

_HOLDING_RE = re.compile(
    r"\b(?:we hold|held that|we conclude|therefore|cannot|does not|"
    r"do not|never|must|inherently unequal|no constitutional right|"
    r"unconstitutional|required by the|shall not|overruled|reversed|affirmed)\b",
    re.IGNORECASE,
)

_DISSENT_RE = re.compile(
    r"\b(?:dissent(?:ing)?\s+opinion|in dissent|i dissent|concur(?:ring)?\s+in|"
    r"syllabus|headnote)\b",
    re.IGNORECASE,
)

_TIMELINE_RE = re.compile(
    r"(?:amended|suspended|repealed|superseded|effective\s+(?:from|on|date)|"
    r"in force|until|commencing|entered into force)",
    re.IGNORECASE,
)

_URL_DATE_RE = re.compile(r"/(19\d{2}|20\d{2})/(\d{2})/(\d{2})(?:/|$)")

_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "was",
        "with",
        "what",
        "when",
        "where",
        "which",
        "who",
    }
)

_ROLE_PROFILES: tuple[tuple[frozenset[str], tuple[str, ...], tuple[str, ...]], ...] = (
    (
        frozenset(
            {
                "finance",
                "financial",
                "accounting",
                "investor",
                "cfo",
                "billing",
                "procurement",
            }
        ),
        (
            "pricing",
            "billing",
            "cost",
            "free tier",
            "minimum charge",
            "allowance",
            "revenue",
            "budget",
            "usd",
        ),
        ("sec.gov", "investor.", "pricing.", "finance."),
    ),
    (
        frozenset(
            {
                "security",
                "secure",
                "cybersecurity",
                "ciso",
                "risk",
                "compliance",
                "infosec",
            }
        ),
        (
            "security",
            "isolation",
            "encryption",
            "at-rest",
            "compliance",
            "vulnerability",
            "patches",
            "sandbox",
            "kms",
            "advisory",
        ),
        (
            "nist.gov",
            "cve.org",
            "security.",
            "cloudflare.com",
            "docs.aws.amazon.com",
            "cloud.google.com",
        ),
    ),
    (
        frozenset(
            {
                "engineering",
                "engineer",
                "developer",
                "technical",
                "devops",
                "sre",
                "architect",
            }
        ),
        (
            "documentation",
            "limits",
            "memory",
            "cpu",
            "performance",
            "api",
            "runtime",
            "architecture",
            "benchmark",
            "changelog",
        ),
        ("developer.", "developers.", "docs.", "github.com", "mozilla.org"),
    ),
    (
        frozenset(
            {
                "disaster",
                "relief",
                "emergency",
                "humanitarian",
                "response",
                "coordinator",
            }
        ),
        (
            "disaster",
            "relief",
            "emergency",
            "deployment",
            "shelter",
            "rations",
            "meals",
            "crisis",
            "water",
            "portable",
        ),
        (".gov", "redcross", "fema"),
    ),
    (
        frozenset(
            {
                "festival",
                "event",
                "concert",
                "catering",
                "outdoor",
                "planner",
                "hospitality",
            }
        ),
        (
            "festival",
            "event",
            "crowd",
            "vendor",
            "permit",
            "outdoor",
            "power",
            "generator",
            "service",
            "throughput",
        ),
        (),
    ),
    (
        frozenset(
            {
                "cooking",
                "culinary",
                "course",
                "teaching",
                "education",
                "community",
                "instructor",
            }
        ),
        (
            "course",
            "class",
            "training",
            "lesson",
            "community",
            "kitchen",
            "instruction",
            "curriculum",
            "workshop",
        ),
        (".edu", ".org"),
    ),
)


def authority_score(url: str) -> float:
    """Estimate baseline domain authority in [0.45, 0.94]."""
    host = (urlsplit(url).hostname or "").lower()
    if (
        host.endswith(".gov")
        or host.endswith(".gov.uk")
        or any(host == s or host.endswith("." + s) for s in _PRIMARY_SUFFIXES)
    ):
        return 0.92
    if host.endswith(".edu") or any(
        host == s or host.endswith("." + s) for s in _ESTABLISHED_SUFFIXES
    ):
        return 0.78
    return 0.55


def spam_score(url: str, title: str, text: str) -> float:
    """Estimate commercial spam/affiliate/listicle risk in [0, 1]."""
    score = 0.0
    params = parse_qs(urlsplit(url).query)
    if any(k.lower() in _AFFILIATE_PARAMS for k in params):
        score += 0.35
    aff_hits = len(_AFFILIATE_TEXT_RE.findall(text[:8000]))
    if aff_hits:
        score += min(0.45, 0.22 * aff_hits)
    if _LISTICLE_TITLE_RE.search(title):
        score += 0.25
    if score > 0 and evidence_score(text) < 0.2:
        score += 0.15
    return min(1.0, score)


def evidence_score(text: str) -> float:
    """Estimate first-hand measurement / primary-evidence density in [0, 1]."""
    hits = len(_EVIDENCE_RE.findall(text[:12000]))
    unit_numbers = len(
        re.findall(
            r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|seconds?|mb|gb|gib|mib|kb|%|vcpu|octets?|million|billion)\b",
            text[:12000],
            re.IGNORECASE,
        )
    )
    return min(1.0, hits * 0.14 + min(unit_numbers, 6) * 0.07)


def _shingles(text: str, k: int = 5) -> set[tuple[str, ...]]:
    words = re.findall(r"[a-z0-9]+", text.lower())[:400]
    if len(words) < k:
        return set()
    return {tuple(words[i : i + k]) for i in range(len(words) - k + 1)}


def duplicate_penalties(texts: Sequence[str], threshold: float = 0.45) -> list[float]:
    """Flag near-duplicate pages via word-shingle Jaccard similarity."""
    sets = [_shingles(t) for t in texts]
    penalties = [0.0] * len(texts)
    for i in range(len(sets)):
        if not sets[i]:
            continue
        for j in range(i + 1, len(sets)):
            if not sets[j]:
                continue
            inter = len(sets[i] & sets[j])
            if not inter:
                continue
            union = len(sets[i] | sets[j])
            if union and inter / union >= threshold:
                # Penalize the later duplicate more; keep first mildly reduced.
                penalties[i] = max(penalties[i], 0.12)
                penalties[j] = max(penalties[j], 0.30)
    return penalties


def role_profile(role: str | None) -> tuple[set[str], tuple[str, ...]]:
    """Return expanded intent terms and preferred domain markers for a role."""
    if not role:
        return set(), ()
    tokens = {
        tok
        for tok in re.findall(r"[a-z0-9]+", role.lower())
        if len(tok) > 2 and tok not in _STOP_WORDS
    }
    terms = set(tokens)
    domains: list[str] = []
    for triggers, extra_terms, extra_domains in _ROLE_PROFILES:
        if tokens & triggers:
            terms.update(extra_terms)
            domains.extend(extra_domains)
    return terms, tuple(domains)


def role_search_query(query: str, role: str | None) -> str | None:
    """Augment a search query with concise role-intent terms."""
    if not role:
        return None
    tokens = [
        tok
        for tok in re.findall(r"[a-z0-9]+", role.lower())
        if len(tok) > 2 and tok not in _STOP_WORDS
    ]
    token_set = set(tokens)
    ordered: list[str] = []
    for triggers, extra_terms, _ in _ROLE_PROFILES:
        if token_set & triggers:
            ordered.extend(extra_terms)
            break
    if not ordered:
        ordered.extend(tokens)
    lowered_q = query.lower()
    extra = [t for t in dict.fromkeys(ordered) if t not in lowered_q][:5]
    return " ".join(dict.fromkeys((query, *extra))) if extra else query


def role_relevance(url: str, title: str, text: str, role: str | None) -> float:
    """Return a normalized [0, 1] role-alignment score."""
    if not role:
        return 0.0
    terms, domains = role_profile(role)
    if not terms:
        return 0.0
    host = (urlsplit(url).hostname or "").lower()
    haystack = f"{title} {text[:8000]}".lower()
    matched = sum(1 for term in terms if term in haystack)
    term_score = min(1.0, matched / max(2, min(4, len(terms))))
    domain_hit = 0.0
    if domains and any(
        host.startswith(d)
        if d.endswith(".")
        else host.endswith(d)
        if d.startswith(".")
        else (host == d or host.endswith("." + d))
        for d in domains
    ):
        domain_hit = 0.25
    return min(1.0, 0.75 * term_score + domain_hit)


def claim_support_score(query: str, title: str, text: str) -> float:
    """Score how directly text supports or adjudicates the query's claim."""
    lowered = f"{title} {text}".lower()
    score = 0.0
    quoted = re.findall(r'"([^"]{6,160})"', query)
    for phrase in quoted:
        p = phrase.lower()
        if p in lowered:
            score += 0.35
        else:
            p_terms = {t for t in re.findall(r"[a-z0-9]+", p) if len(t) > 2}
            if p_terms:
                hit = sum(1 for t in p_terms if t in lowered) / len(p_terms)
                score += 0.22 * hit
    if _HOLDING_RE.search(text):
        score += 0.18
    if _DISSENT_RE.search(title) or (
        _DISSENT_RE.search(text[:250]) and not _HOLDING_RE.search(text[:250])
    ):
        score -= 0.20
    return max(0.0, min(1.0, score))


def extract_best_date(
    *,
    headers: dict[str, str] | None = None,
    url: str = "",
    meta_date: str | None = None,
    json_ld_dates: Sequence[str] = (),
    text: str = "",
) -> str | None:
    """Pick the most authoritative normalized YYYY-MM-DD date available."""
    if meta_date:
        return meta_date
    if json_ld_dates:
        return max(json_ld_dates)
    if text:
        hint = extract_temporal_hint(text)
        if hint:
            return hint
    if headers:
        for key, value in headers.items():
            if key.lower() == "last-modified":
                parsed = normalize_iso_date(value)
                if parsed:
                    return parsed
    url_match = _URL_DATE_RE.search(url)
    if url_match:
        return normalize_iso_date("-".join(url_match.groups()))
    return None


def supersession_warnings(text: str) -> list[dict[str, str]]:
    """Return outdated warning if text marks itself superseded/deprecated."""
    if _OUTDATED_RE.search(text):
        return [
            {
                "code": "outdated",
                "detail": (
                    "The source indicates that this information may no longer "
                    "be current."
                ),
            }
        ]
    return []


def extract_timeline_lines(text: str, limit: int = 8) -> list[str]:
    """Extract dated amendment/suspension/effective sentences for timelines."""
    out: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or len(s) > 360:
            continue
        if _TIMELINE_RE.search(s) and re.search(r"\b(?:19|20)\d{2}\b", s):
            out.append(s)
            if len(out) >= limit:
                break
    return out


def compute_trust(
    url: str,
    title: str,
    text: str,
    *,
    relevance: float = 0.5,
    spam: float | None = None,
    evidence: float | None = None,
    dup_penalty: float = 0.0,
    has_injection: bool = False,
    login_wall: bool = False,
    outdated: bool = False,
) -> float:
    """Compute a calibrated [0, 1] trust score from all blocker signals."""
    base = authority_score(url)
    ev = evidence_score(text) if evidence is None else evidence
    sp = spam_score(url, title, text) if spam is None else spam
    score = 0.58 * base + 0.22 * ev + 0.20 * max(0.0, min(1.0, relevance))
    score -= 0.40 * sp
    score -= dup_penalty
    if has_injection:
        score -= 0.22
    if login_wall:
        score -= 0.28
    if outdated:
        score -= 0.12
    return round(max(0.0, min(1.0, score)), 2)


__all__ = [
    "authority_score",
    "claim_support_score",
    "compute_trust",
    "duplicate_penalties",
    "evidence_score",
    "extract_best_date",
    "extract_timeline_lines",
    "role_profile",
    "role_relevance",
    "role_search_query",
    "spam_score",
    "supersession_warnings",
]
