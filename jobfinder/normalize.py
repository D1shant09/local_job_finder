"""Text, URL, identity and unified job-schema normalization helpers."""

from __future__ import annotations

import hashlib
import html
import re
import time
import uuid
from datetime import date, datetime, timezone
from difflib import SequenceMatcher
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .models import Job

_WS_RE = re.compile(r"\s+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

_TRACKING_PARAMS = {
    "ashby_jid",
    "fbclid",
    "gclid",
    "gh_jid",
    "gh_src",
    "igshid",
    "lever-origin",
    "lever-source",
    "mc_cid",
    "mc_eid",
    "ref",
    "referrer",
    "source",
    "src",
    "tracking",
    "yclid",
    "_hsenc",
    "_hsmi",
}
_TRACKING_PREFIXES = ("utm_", "pk_", "mtm_", "lever-")
_DISALLOWED_SCHEMES = ("javascript:", "vbscript:", "data:", "file:", "about:", "blob:")

_EMPLOYMENT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(full[\s-]?time)\b", re.I), "Full-time"),
    (re.compile(r"\b(part[\s-]?time)\b", re.I), "Part-time"),
    (re.compile(r"\b(intern(?:ship)?)\b", re.I), "Internship"),
    (re.compile(r"\b(contract(?:or)?)\b", re.I), "Contract"),
    (re.compile(r"\b(freelance)\b", re.I), "Freelance"),
    (re.compile(r"\b(temp(?:orary)?)\b", re.I), "Temporary"),
)

_HYBRID_RE = re.compile(r"\bhybrid\b", re.I)
_REMOTE_MODE_RE = re.compile(
    r"\b(remote|work from home|wfh|distributed|anywhere|telecommute)\b", re.I
)
_PAN_INDIA_RE = re.compile(r"\b(?:pan[\s-]?india|anywhere\s+in\s+india)\b", re.I)
_ONSITE_RE = re.compile(
    r"\b(on[\s-]?site|in[\s-]?office|in[\s-]?person)\b", re.I
)

_ISO_COUNTRY_MAP = {
    "IN": "India",
    "US": "United States",
    "USA": "United States",
    "GB": "United Kingdom",
    "UK": "United Kingdom",
    "CA": "Canada",
    "DE": "Germany",
    "FR": "France",
    "NL": "Netherlands",
    "SG": "Singapore",
    "AU": "Australia",
    "IE": "Ireland",
    "ES": "Spain",
    "PL": "Poland",
    "BR": "Brazil",
    "IL": "Israel",
    "AE": "UAE",
    "JP": "Japan",
}

_COUNTRY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(india|pan[\s-]?india|bengaluru|bangalore|hyderabad|pune|mumbai|delhi|"
            r"new delhi|delhi\s*ncr|ncr|gurgaon|gurugram|noida|chennai|kolkata|"
            r"ahmedabad|chandigarh|kochi|trivandrum|thiruvananthapuram|jaipur|"
            r"indore|coimbatore|vadodara|nagpur|surat|bharat)\b|\bIN-[A-Z]{2}-",
            re.I,
        ),
        "India",
    ),
    (
        re.compile(
            r"\b(united states|u\.s\.a\.?|usa|san francisco|new york|nyc|"
            r"seattle|austin|boston|chicago|los angeles|denver|atlanta|"
            r"california|texas|washington)\b",
            re.I,
        ),
        "United States",
    ),
    (
        re.compile(
            r"(?:,\s*(?:US|CA|NY|TX|WA|MA|IL|CO|GA|FL|VA|NC|NJ|PA)\b|\bUS\s+only\b)"
        ),
        "United States",
    ),
    (
        re.compile(
            r"\b(united kingdom|u\.k\.|uk|london|manchester|edinburgh|england|britain)\b",
            re.I,
        ),
        "United Kingdom",
    ),
    (
        re.compile(r"\b(canada|toronto|vancouver|montreal|ottawa)\b", re.I),
        "Canada",
    ),
    (
        re.compile(r"\b(germany|berlin|munich|münchen|frankfurt|hamburg)\b", re.I),
        "Germany",
    ),
    (re.compile(r"\b(france|paris|lyon)\b", re.I), "France"),
    (re.compile(r"\b(netherlands|amsterdam|rotterdam)\b", re.I), "Netherlands"),
    (re.compile(r"\b(singapore)\b", re.I), "Singapore"),
    (
        re.compile(r"\b(australia|sydney|melbourne|brisbane)\b", re.I),
        "Australia",
    ),
    (re.compile(r"\b(ireland|dublin)\b", re.I), "Ireland"),
    (re.compile(r"\b(spain|madrid|barcelona)\b", re.I), "Spain"),
    (re.compile(r"\b(poland|warsaw|krakow)\b", re.I), "Poland"),
    (re.compile(r"\b(brazil|sao paulo|são paulo)\b", re.I), "Brazil"),
    (re.compile(r"\b(israel|tel aviv)\b", re.I), "Israel"),
    (re.compile(r"\b(uae|united arab emirates|dubai|abu dhabi)\b", re.I), "UAE"),
    (re.compile(r"\b(japan|tokyo)\b", re.I), "Japan"),
)

_GRADE_BLIND_RE = re.compile(
    r"\b(member\s+of\s+technical\s+staff|lead\s+generation|"
    r"(?:assistant|associate)\s+vice\s+president)\b",
    re.I,
)
_ENTRY_LEVEL_RE = re.compile(
    r"\b(entry[\s-]?level|junior|jr\.?|graduate(?:\s+engineer\s+trainee|\s+trainee)?|"
    r"trainee\s+engineer|new grad|fresher|sde[\s-]?(?:1|i)|sdet[\s-]?(?:1|i)|"
    r"(?:software|backend|frontend|full[\s-]?stack|data)\s+(?:engineer|developer)\s+(?:1|i))\b",
    re.I,
)
_INTERN_LEVEL_RE = re.compile(r"\b(intern|internship|apprentice|trainee)\b", re.I)
_LEAD_LEVEL_RE = re.compile(
    r"\b(staff|principal|distinguished|fellow|director|vp|vice president|head of|architect|tech lead|team lead)\b",
    re.I,
)
_SENIOR_LEVEL_RE = re.compile(
    r"\b(senior|sr\.?|lead|manager|sde[\s-]?(?:3|iii)|sdet[\s-]?(?:3|iii))\b", re.I
)
_MID_LEVEL_RE = re.compile(
    r"\b(mid[\s-]?level|intermediate|sde[\s-]?(?:2|ii)|sdet[\s-]?(?:2|ii)|"
    r"(?:software|backend|frontend|full[\s-]?stack|data|machine\s+learning)\s+(?:engineer|developer)\s+(?:2|ii))\b",
    re.I,
)

_YEARS_EXP_PATTERNS = (
    re.compile(r"(\d{1,2})\s*\+?\s*(?:-|–|to)\s*(\d{1,2})\s*\+?\s*years?", re.I),
    re.compile(r"(\d{1,2})\s*\+\s*years?", re.I),
    re.compile(
        r"(\d{1,2})\s*years?\s*(?:of\s+)?(?:[a-z][a-z\-]*\s+){0,2}experience", re.I
    ),
    re.compile(
        r"(?:minimum|min\.?|at\s+least|requires?|requirement[s]?:?)\s*(?:of\s+)?"
        r"(\d{1,2})\s*\+?\s*years?",
        re.I,
    ),
)

# Canonical skill -> regex patterns
_SKILL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("python", re.compile(r"(?<![a-z0-9])python(?![a-z0-9])", re.I)),
    ("java", re.compile(r"(?<![a-z0-9])java(?![a-z0-9])", re.I)),
    ("javascript", re.compile(r"(?<![a-z0-9])(?:javascript|js)(?![a-z0-9])", re.I)),
    ("typescript", re.compile(r"(?<![a-z0-9])(?:typescript|ts)(?![a-z0-9])", re.I)),
    ("go", re.compile(r"(?<![a-z0-9])golang(?![a-z0-9])|\bGo\b")),
    ("rust", re.compile(r"(?<![a-z0-9])rust(?![a-z0-9])", re.I)),
    ("c++", re.compile(r"(?<![a-z0-9])c\+\+(?![a-z0-9])", re.I)),
    ("c#", re.compile(r"(?<![a-z0-9])c#(?![a-z0-9])", re.I)),
    ("sql", re.compile(r"(?<![a-z0-9])sql(?![a-z0-9])", re.I)),
    ("postgresql", re.compile(r"(?<![a-z0-9])postgres(?:ql)?(?![a-z0-9])", re.I)),
    ("mysql", re.compile(r"(?<![a-z0-9])mysql(?![a-z0-9])", re.I)),
    ("sqlite", re.compile(r"(?<![a-z0-9])sqlite(?![a-z0-9])", re.I)),
    ("mongodb", re.compile(r"(?<![a-z0-9])mongo(?:db)?(?![a-z0-9])", re.I)),
    ("redis", re.compile(r"(?<![a-z0-9])redis(?![a-z0-9])", re.I)),
    ("kafka", re.compile(r"(?<![a-z0-9])kafka(?![a-z0-9])", re.I)),
    ("fastapi", re.compile(r"(?<![a-z0-9])fastapi(?![a-z0-9])", re.I)),
    ("django", re.compile(r"(?<![a-z0-9])django(?![a-z0-9])", re.I)),
    ("flask", re.compile(r"(?<![a-z0-9])flask(?![a-z0-9])", re.I)),
    ("node.js", re.compile(r"(?<![a-z0-9])node\.?js(?![a-z0-9])", re.I)),
    ("react", re.compile(r"(?<![a-z0-9])react(?:\.?js)?(?![a-z0-9])", re.I)),
    ("next.js", re.compile(r"(?<![a-z0-9])next\.?js(?![a-z0-9])", re.I)),
    ("vue", re.compile(r"(?<![a-z0-9])vue(?:\.?js)?(?![a-z0-9])", re.I)),
    ("angular", re.compile(r"(?<![a-z0-9])angular(?![a-z0-9])", re.I)),
    ("rest apis", re.compile(r"(?<![a-z0-9])rest(?:ful)?\s*apis?(?![a-z0-9])", re.I)),
    ("graphql", re.compile(r"(?<![a-z0-9])graphql(?![a-z0-9])", re.I)),
    ("docker", re.compile(r"(?<![a-z0-9])docker(?![a-z0-9])", re.I)),
    ("kubernetes", re.compile(r"(?<![a-z0-9])(?:kubernetes|k8s)(?![a-z0-9])", re.I)),
    ("aws", re.compile(r"(?<![a-z0-9])(?:aws|amazon web services)(?![a-z0-9])", re.I)),
    ("gcp", re.compile(r"(?<![a-z0-9])(?:gcp|google cloud(?: platform)?)(?![a-z0-9])", re.I)),
    ("azure", re.compile(r"(?<![a-z0-9])azure(?![a-z0-9])", re.I)),
    ("terraform", re.compile(r"(?<![a-z0-9])terraform(?![a-z0-9])", re.I)),
    ("linux", re.compile(r"(?<![a-z0-9])linux(?![a-z0-9])", re.I)),
    ("git", re.compile(r"(?<![a-z0-9])git(?![a-z0-9])", re.I)),
    ("ci/cd", re.compile(r"(?<![a-z0-9])ci\s*/?\s*cd(?![a-z0-9])", re.I)),
    ("pytest", re.compile(r"(?<![a-z0-9])pytest(?![a-z0-9])", re.I)),
    ("pandas", re.compile(r"(?<![a-z0-9])pandas(?![a-z0-9])", re.I)),
    ("numpy", re.compile(r"(?<![a-z0-9])numpy(?![a-z0-9])", re.I)),
    ("pytorch", re.compile(r"(?<![a-z0-9])pytorch(?![a-z0-9])", re.I)),
    ("tensorflow", re.compile(r"(?<![a-z0-9])tensorflow(?![a-z0-9])", re.I)),
    ("scikit-learn", re.compile(r"(?<![a-z0-9])scikit-?learn(?![a-z0-9])", re.I)),
    ("html", re.compile(r"(?<![a-z0-9])html5?(?![a-z0-9])", re.I)),
    ("css", re.compile(r"(?<![a-z0-9])css3?(?![a-z0-9])", re.I)),
    ("microservices", re.compile(r"(?<![a-z0-9])microservices?(?![a-z0-9])", re.I)),
    ("spark", re.compile(r"(?<![a-z0-9])(?:apache\s+)?spark(?![a-z0-9])", re.I)),
    ("airflow", re.compile(r"(?<![a-z0-9])airflow(?![a-z0-9])", re.I)),
    ("elasticsearch", re.compile(r"(?<![a-z0-9])elasticsearch(?![a-z0-9])", re.I)),
    ("spring boot", re.compile(r"(?<![a-z0-9])spring\s*boot(?![a-z0-9])", re.I)),
    ("express", re.compile(r"(?<![a-z0-9])express(?:\.?js)?(?![a-z0-9])", re.I)),
    ("tailwind", re.compile(r"(?<![a-z0-9])tailwind(?:\s*css)?(?![a-z0-9])", re.I)),
    ("celery", re.compile(r"(?<![a-z0-9])celery(?![a-z0-9])", re.I)),
    ("sqlalchemy", re.compile(r"(?<![a-z0-9])sqlalchemy(?![a-z0-9])", re.I)),
    ("pydantic", re.compile(r"(?<![a-z0-9])pydantic(?![a-z0-9])", re.I)),
    ("rag", re.compile(r"(?<![a-z0-9])rag(?:\s+pipelines?)?(?![a-z0-9])", re.I)),
    ("hugging face", re.compile(r"(?<![a-z0-9])hugging\s*face(?![a-z0-9])", re.I)),
    ("langchain", re.compile(r"(?<![a-z0-9])langchain(?![a-z0-9])", re.I)),
    ("llm", re.compile(r"(?<![a-z0-9])llms?(?![a-z0-9])", re.I)),
    ("vector databases", re.compile(r"(?<![a-z0-9])vector\s*databases?(?![a-z0-9])", re.I)),
    ("playwright", re.compile(r"(?<![a-z0-9])playwright(?![a-z0-9])", re.I)),
    ("selenium", re.compile(r"(?<![a-z0-9])selenium(?![a-z0-9])", re.I)),
    ("github actions", re.compile(r"(?<![a-z0-9])github\s+actions(?![a-z0-9])", re.I)),
    ("postman", re.compile(r"(?<![a-z0-9])postman(?![a-z0-9])", re.I)),
    ("ruby", re.compile(r"(?<![a-z0-9])ruby(?![a-z0-9])", re.I)),
    ("php", re.compile(r"(?<![a-z0-9])php(?![a-z0-9])", re.I)),
    ("scala", re.compile(r"(?<![a-z0-9])scala(?![a-z0-9])", re.I)),
    ("kotlin", re.compile(r"(?<![a-z0-9])kotlin(?![a-z0-9])", re.I)),
    ("swift", re.compile(r"(?<![a-z0-9])swift(?![a-z0-9])", re.I)),
)

_SKILL_ALIASES = {
    "js": "javascript",
    "ts": "typescript",
    "golang": "go",
    "postgres": "postgresql",
    "k8s": "kubernetes",
    "nodejs": "node.js",
    "reactjs": "react",
    "nextjs": "next.js",
    "rest api": "rest apis",
    "restful": "rest apis",
    "restful apis": "rest apis",
    "cicd": "ci/cd",
}

_CURRENCY_SYMBOL_MAP = {
    "$": "USD",
    "usd": "USD",
    "us$": "USD",
    "€": "EUR",
    "eur": "EUR",
    "£": "GBP",
    "gbp": "GBP",
    "₹": "INR",
    "inr": "INR",
    "rs": "INR",
    "rs.": "INR",
    "cad": "CAD",
    "c$": "CAD",
    "aud": "AUD",
    "a$": "AUD",
    "sgd": "SGD",
    "s$": "SGD",
}

_SALARY_RANGE_RE = re.compile(
    r"(?P<cur>US\$|C\$|A\$|S\$|\$|€|£|₹|USD|EUR|GBP|INR|CAD|AUD|SGD|Rs\.?)\s*"
    r"(?P<min>\d[\d,]*(?:\.\d+)?)\s*(?P<min_k>[kKlL])?"
    r"(?:\s*(?:-|–|to)\s*"
    r"(?:US\$|C\$|A\$|S\$|\$|€|£|₹|USD|EUR|GBP|INR|CAD|AUD|SGD|Rs\.?)?\s*"
    r"(?P<max>\d[\d,]*(?:\.\d+)?)\s*(?P<max_k>[kKlL])?)?",
    re.I,
)
_LPA_RE = re.compile(
    r"(?P<min>\d+(?:\.\d+)?)\s*(?:(?:-|–|to)\s*(?P<max>\d+(?:\.\d+)?))?\s*LPA\b",
    re.I,
)


def collapse_ws(value: str) -> str:
    return _WS_RE.sub(" ", (value or "").strip())


def strip_html(value: str) -> str:
    """Convert an RSS/HTML fragment to plain text without external deps."""
    if not value:
        return ""
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", value)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</p\s*>", "\n", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = html.unescape(text)
    lines = [collapse_ws(line) for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def truncate(value: str, limit: int) -> str:
    value = value or ""
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)].rstrip() + "…"


def is_safe_http_url(url: str) -> bool:
    """Return True only for well-formed http/https URLs without control chars."""
    text = (url or "").strip()
    if not text or any(c.isspace() or ord(c) < 32 for c in text):
        return False
    try:
        parts = urlsplit(text)
    except ValueError:
        return False
    return parts.scheme.lower() in {"http", "https"} and bool(parts.netloc)


def normalize_url(url: str) -> str:
    """Canonicalize an HTTP(S) URL for deduplication.

    Rejects non-HTTP(S) schemes (such as ``javascript:``, ``file:``, ``data:``)
    by returning ``""``. Removes tracking parameters, fragments, default ports
    and trailing slashes.
    """
    url = (url or "").strip()
    if not url or any(c.isspace() or ord(c) < 32 for c in url):
        return ""
    if url.lower().startswith(_DISALLOWED_SCHEMES):
        return ""
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        scheme_prefix = url.split("://", 1)[0].lower()
        if scheme_prefix not in {"http", "https"}:
            return ""
    else:
        url = "https://" + url
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""

    scheme = (parts.scheme or "").lower()
    if scheme not in {"http", "https"} or not parts.netloc:
        return ""
    netloc = parts.netloc.lower()
    if netloc.endswith(":80") and scheme == "http":
        netloc = netloc[:-3]
    elif netloc.endswith(":443") and scheme == "https":
        netloc = netloc[:-4]

    path = parts.path or "/"
    if path != "/":
        path = path.rstrip("/")

    kept: list[tuple[str, str]] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        lower = key.lower()
        if lower in _TRACKING_PARAMS or lower.startswith(_TRACKING_PREFIXES):
            continue
        kept.append((key, value))
    kept.sort()
    query = urlencode(kept, doseq=True)
    return urlunsplit((scheme, netloc, path, query, ""))


def _slug(value: str) -> str:
    return _NON_ALNUM_RE.sub(" ", (value or "").casefold()).strip()


def fingerprint(title: str, company: str = "", location: str = "", url: str = "") -> str:
    """Stable identity used to deduplicate jobs across feeds.

    Prefers company+title+location so the same role syndicated on two boards
    matches. Falls back to the canonical URL when the title is missing.
    """
    title_key = _slug(title)
    if not title_key:
        basis = normalize_url(url)
    else:
        basis = f"{_slug(company)}|{title_key}|{_slug(location)}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


def content_hash(text: str) -> str:
    return hashlib.sha256(_slug(text).encode("utf-8")).hexdigest()


def text_similarity(a: str, b: str) -> float:
    """Normalized token + sequence similarity in [0.0, 1.0].

    For long texts (descriptions), compares distinct meaningful tokens (>3 chars)
    so short boilerplate words do not inflate similarity across distinct roles.
    """
    sa = _slug(a)
    sb = _slug(b)
    if not sa or not sb:
        return 0.0
    if sa == sb:
        return 1.0
    raw_a = sa.split()
    raw_b = sb.split()
    if len(raw_a) > 8 and len(raw_b) > 8:
        tokens_a = {w for w in raw_a if len(w) > 3}
        tokens_b = {w for w in raw_b if len(w) > 3}
        if not tokens_a or not tokens_b:
            return 0.0
        union = tokens_a | tokens_b
        return len(tokens_a & tokens_b) / len(union)
    tokens_a = set(raw_a)
    tokens_b = set(raw_b)
    union = tokens_a | tokens_b
    jaccard = len(tokens_a & tokens_b) / len(union) if union else 0.0
    seq = SequenceMatcher(None, sa[:500], sb[:500]).ratio()
    return 0.6 * jaccard + 0.4 * seq


def parse_date(value: object) -> str | None:
    """Return an ISO date (YYYY-MM-DD) for many common input shapes."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time.struct_time):
        try:
            return date(value.tm_year, value.tm_mon, value.tm_mday).isoformat()
        except ValueError:
            return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, timezone.utc).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            pass
        for fmt in (
            "%a, %d %b %Y %H:%M:%S %z",
            "%a, %d %b %Y %H:%M:%S %Z",
            "%Y-%m-%d",
            "%d %b %Y",
            "%b %d, %Y",
        ):
            try:
                return datetime.strptime(raw, fmt).date().isoformat()
            except ValueError:
                continue
    return None


def is_remote(location: str) -> bool:
    cleaned = _PAN_INDIA_RE.sub(" ", location or "")
    low = cleaned.casefold()
    return "remote" in low or "anywhere" in low


def extract_work_mode(
    location: str = "",
    title: str = "",
    description: str = "",
    explicit: str = "",
) -> str:
    """Deterministically classify work mode: remote | hybrid | onsite | unknown."""
    exp = (explicit or "").strip().casefold()
    if exp:
        if "hybrid" in exp:
            return "hybrid"
        if "remote" in exp:
            return "remote"
        if any(tok in exp for tok in ("onsite", "on-site", "on_site", "office", "person")):
            return "onsite"

    # Strip "Pan India" / "Anywhere in India" before matching "anywhere" as remote.
    primary = _PAN_INDIA_RE.sub(" ", " ".join(filter(None, [location, title])))
    if _HYBRID_RE.search(primary):
        return "hybrid"
    if _REMOTE_MODE_RE.search(primary):
        return "remote"
    if _ONSITE_RE.search(primary):
        return "onsite"

    snippet = _PAN_INDIA_RE.sub(" ", (description or "")[:1500])
    if _HYBRID_RE.search(snippet):
        return "hybrid"
    if _REMOTE_MODE_RE.search(snippet):
        return "remote"
    if _ONSITE_RE.search(snippet):
        return "onsite"
    return "unknown"


def extract_country(location: str = "", work_mode: str = "") -> str:
    """Deterministically infer country name from a location string."""
    loc = collapse_ws(location)
    if not loc:
        return "Global" if work_mode == "remote" else ""
    for pattern, country in _COUNTRY_PATTERNS:
        if pattern.search(loc):
            return country
    if re.search(r"\b(worldwide|anywhere|global|distributed)\b", loc, re.I):
        return "Global"
    return ""


def normalize_employment_type(
    value: str = "", title: str = "", description: str = ""
) -> str:
    """Normalize employment type into canonical labels."""
    for text in (value, title, (description or "")[:600]):
        if not text:
            continue
        for pattern, label in _EMPLOYMENT_PATTERNS:
            if pattern.search(text):
                return label
    return ""


def _min_stated_years(text: str) -> int | None:
    lowered = (text or "").casefold()
    found: list[int] = []
    for pattern in _YEARS_EXP_PATTERNS:
        for m in pattern.finditer(lowered):
            if pattern in _YEARS_EXP_PATTERNS[:2]:
                window = lowered[max(0, m.start() - 60) : m.end() + 60]
                if not any(
                    tok in window
                    for tok in ("experience", "exp.", "background", "working with")
                ):
                    continue
            try:
                found.append(int(m.group(1)))
            except (TypeError, ValueError):
                continue
    return min(found) if found else None


def extract_experience_level(title: str = "", description: str = "") -> str:
    """Deterministically classify seniority: intern|entry|mid|senior|lead|unknown."""
    title_text = _GRADE_BLIND_RE.sub(" ", title or "")
    # Order matches freehire: explicit entry/graduate-trainee beats bare trainee/intern;
    # senior/lead beats entry unless qualified; Indian SDE-1/I vs SDE-2/II vs SDE-3/III respected.
    if _LEAD_LEVEL_RE.search(title_text):
        return "lead"
    if _SENIOR_LEVEL_RE.search(title_text):
        return "senior"
    if _MID_LEVEL_RE.search(title_text):
        return "mid"
    if _ENTRY_LEVEL_RE.search(title_text):
        return "entry"
    if _INTERN_LEVEL_RE.search(title_text):
        return "intern"

    years = _min_stated_years(f"{title_text}\n{(description or '')[:2000]}")
    if years is not None:
        if years <= 2:
            return "entry"
        if years <= 5:
            return "mid"
        return "senior"

    desc_head = _GRADE_BLIND_RE.sub(" ", (description or "")[:1000])
    if _ENTRY_LEVEL_RE.search(desc_head):
        return "entry"
    if _INTERN_LEVEL_RE.search(desc_head):
        return "intern"
    return "unknown"


def normalize_skill_name(skill: str) -> str:
    cleaned = collapse_ws(skill).casefold()
    return _SKILL_ALIASES.get(cleaned, cleaned)


def extract_skills(
    title: str = "",
    description: str = "",
    extra_skills: list[str] | None = None,
) -> list[str]:
    """Deterministically extract canonical technical skills from job text."""
    text = f"{title or ''}\n{description or ''}"
    found: list[str] = []
    seen: set[str] = set()

    for raw in extra_skills or []:
        norm = normalize_skill_name(str(raw))
        if norm and norm not in seen:
            seen.add(norm)
            found.append(norm)

    for canonical, pattern in _SKILL_PATTERNS:
        if canonical not in seen and pattern.search(text):
            seen.add(canonical)
            found.append(canonical)
    return found


def _scale_salary_number(raw: str, suffix: str | None) -> float | None:
    try:
        val = float(raw.replace(",", ""))
    except ValueError:
        return None
    if suffix:
        suf = suffix.lower()
        if suf == "k":
            val *= 1000.0
        elif suf == "l":
            val *= 100000.0
    return val


def extract_salary(
    text: str = "",
    salary_min: float | None = None,
    salary_max: float | None = None,
    currency: str = "",
) -> tuple[float | None, float | None, str, str]:
    """Extract normalized ``(salary_min, salary_max, currency, display_text)``."""
    cur = (currency or "").strip().upper()
    smin = float(salary_min) if salary_min is not None else None
    smax = float(salary_max) if salary_max is not None else None

    if smin is None and smax is None and text:
        lpa = _LPA_RE.search(text)
        if lpa:
            smin = float(lpa.group("min")) * 100000.0
            smax = float(lpa.group("max")) * 100000.0 if lpa.group("max") else smin
            cur = cur or "INR"
        else:
            match = _SALARY_RANGE_RE.search(text)
            if match:
                raw_cur = match.group("cur").strip().lower()
                cur = cur or _CURRENCY_SYMBOL_MAP.get(raw_cur, raw_cur.upper())
                smin = _scale_salary_number(match.group("min"), match.group("min_k"))
                if match.group("max"):
                    smax = _scale_salary_number(match.group("max"), match.group("max_k"))
                    if (
                        smin is not None
                        and smax is not None
                        and match.group("max_k")
                        and not match.group("min_k")
                        and smin < 1000
                    ):
                        # Handle "$100 - 130k" where k only appears on upper bound.
                        smin = _scale_salary_number(match.group("min"), match.group("max_k"))

    display = ""
    if smin is not None and smax is not None:
        lo = int(smin) if smin.is_integer() else round(smin, 2)
        hi = int(smax) if smax.is_integer() else round(smax, 2)
        display = f"{cur} {lo}-{hi}".strip() if lo != hi else f"{cur} {lo}".strip()
    elif smin is not None:
        lo = int(smin) if smin.is_integer() else round(smin, 2)
        display = f"{cur} {lo}+".strip()
    elif smax is not None:
        hi = int(smax) if smax.is_integer() else round(smax, 2)
        display = f"{cur} up to {hi}".strip()
    return smin, smax, cur, display


def stable_job_id(
    canonical_url: str = "",
    source_type: str = "",
    external_id: str = "",
    fp: str = "",
) -> str:
    """Return a deterministic UUIDv5 identifier for a job."""
    ext = (external_id or "").strip()
    stype = (source_type or "").strip().lower()
    if stype and ext and not ext.startswith(("http://", "https://")):
        basis = f"ats:{stype}:{ext}"
    elif canonical_url:
        basis = f"url:{canonical_url}"
    else:
        basis = f"fp:{fp}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, basis))


def normalize_job(job: Job) -> Job:
    """Normalize a :class:`Job` onto the unified schema in-place and return it."""
    raw = job.raw if isinstance(job.raw, dict) else {}

    job.title = collapse_ws(job.title)
    job.company = collapse_ws(job.company)
    job.location = collapse_ws(job.location)
    job.source = collapse_ws(job.source)
    job.source_type = (
        job.source_type or str(raw.get("source_type") or "")
    ).strip().lower()

    raw_original = (job.original_url or str(raw.get("original_url") or "") or job.url).strip()
    canonical = normalize_url(job.url or raw_original)
    original = raw_original if is_safe_http_url(raw_original) else canonical
    raw_apply = (
        job.application_url
        or str(raw.get("application_url") or "")
        or original
        or canonical
    ).strip()
    job.original_url = original or canonical
    job.url = canonical or original
    job.application_url = raw_apply if is_safe_http_url(raw_apply) else job.url

    posted = parse_date(job.posted_date or job.posted_at)
    job.posted_date = posted
    job.posted_at = posted

    explicit_mode = job.work_mode or str(raw.get("work_mode") or "")
    if not explicit_mode and raw.get("is_remote"):
        explicit_mode = "remote"
    job.work_mode = extract_work_mode(
        location=job.location,
        title=job.title,
        description=job.description,
        explicit=explicit_mode,
    )
    if not job.country:
        job.country = extract_country(job.location, job.work_mode)
    if not job.country:
        addr_cc = str(raw.get("address_country") or "").strip().upper()
        if addr_cc in _ISO_COUNTRY_MAP:
            job.country = _ISO_COUNTRY_MAP[addr_cc]
    if not job.country:
        for office_loc in raw.get("offices") or []:
            inferred = extract_country(str(office_loc), "")
            if inferred and inferred != "Global":
                job.country = inferred
                break

    emp = normalize_employment_type(
        job.employment_type or job.job_type,
        title=job.title,
        description=job.description,
    )
    job.employment_type = emp or collapse_ws(job.employment_type or job.job_type)
    job.job_type = job.employment_type

    if not job.experience_level or job.experience_level == "unknown":
        job.experience_level = extract_experience_level(job.title, job.description)

    job.required_skills = extract_skills(
        job.title, job.description, extra_skills=job.required_skills
    )

    smin = job.salary_min if job.salary_min is not None else raw.get("salary_min")
    smax = job.salary_max if job.salary_max is not None else raw.get("salary_max")
    cur = job.currency or str(raw.get("currency") or "")
    smin_n, smax_n, cur_n, sal_display = extract_salary(
        job.salary or f"{job.title}\n{job.description[:1500]}",
        salary_min=float(smin) if isinstance(smin, (int, float)) else None,
        salary_max=float(smax) if isinstance(smax, (int, float)) else None,
        currency=cur,
    )
    job.salary_min = smin_n
    job.salary_max = smax_n
    job.currency = cur_n
    if not job.salary and sal_display:
        job.salary = sal_display

    if not job.fingerprint:
        job.fingerprint = fingerprint(job.title, job.company, job.location, job.url)
    if not job.job_id:
        job.job_id = stable_job_id(
            canonical_url=job.url,
            source_type=job.source_type,
            external_id=job.external_id,
            fp=job.fingerprint,
        )
    return job
