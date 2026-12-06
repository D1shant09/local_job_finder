"""Natural-language job search query parser."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..normalize import (
    collapse_ws,
    extract_country,
    extract_skills,
    normalize_employment_type,
)

_STOPWORDS = {
    "a",
    "an",
    "and",
    "any",
    "at",
    "between",
    "experience",
    "exp",
    "find",
    "for",
    "from",
    "get",
    "have",
    "having",
    "in",
    "is",
    "job",
    "jobs",
    "least",
    "less",
    "level",
    "looking",
    "max",
    "maximum",
    "me",
    "min",
    "minimum",
    "more",
    "most",
    "need",
    "needed",
    "of",
    "on",
    "only",
    "opening",
    "openings",
    "or",
    "position",
    "positions",
    "prefer",
    "preferred",
    "require",
    "required",
    "requires",
    "requiring",
    "role",
    "roles",
    "search",
    "show",
    "than",
    "that",
    "the",
    "to",
    "under",
    "up",
    "want",
    "with",
    "work",
    "working",
    "year",
    "years",
    "yr",
    "yrs",
}

_SENIORITY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(intern|internship)\b", re.I), "intern"),
    (
        re.compile(
            r"\b(entry[\s-]?level|junior|jr\.?|fresher|new grad|graduate|trainee|associate)\b",
            re.I,
        ),
        "entry",
    ),
    (re.compile(r"\b(mid[\s-]?level|intermediate)\b", re.I), "mid"),
    (re.compile(r"\b(senior|sr\.?)\b", re.I), "senior"),
    (
        re.compile(r"\b(staff|principal|lead|architect|manager|director)\b", re.I),
        "lead",
    ),
)

_WORK_MODE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(remote|wfh|work from home|anywhere)\b", re.I), "remote"),
    (re.compile(r"\b(hybrid)\b", re.I), "hybrid"),
    (re.compile(r"\b(on[\s-]?site|onsite|in[\s-]?office|in[\s-]?person)\b", re.I), "onsite"),
)

_EXP_RANGE_RE = re.compile(
    r"(\d{1,2})\s*(?:-|–|to)\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?)", re.I
)
_EXP_MAX_RE = re.compile(
    r"(?:less\s+than|under|below|up\s+to|at\s+most|max(?:imum)?|<=|<)\s*"
    r"(\d{1,2})\s*\+?\s*(?:years?|yrs?)",
    re.I,
)
_EXP_MIN_RE = re.compile(
    r"(?:at\s+least|more\s+than|over|min(?:imum)?|>=|>)\s*"
    r"(\d{1,2})\s*\+?\s*(?:years?|yrs?)|(\d{1,2})\s*\+\s*(?:years?|yrs?)",
    re.I,
)
_EXP_EXACT_RE = re.compile(r"\b(\d{1,2})\s*(?:years?|yrs?)\s+(?:of\s+)?experience\b", re.I)

_ROLE_PHRASE_RE = re.compile(
    r"\b((?:[a-zA-Z0-9+#.-]+\s+){0,2}"
    r"(?:developer|engineer|programmer|analyst|scientist|architect|"
    r"designer|manager|administrator|sre|devops|qa|tester|consultant|intern))\b",
    re.I,
)

_IN_LOCATION_RE = re.compile(
    r"\bin\s+([A-Za-z][A-Za-z\s.-]{1,40}?)(?=,|\bremote\b|\bhybrid\b|\bon[\s-]?site\b|\brequiring\b|\bwith\b|\bfor\b|$)",
    re.I,
)

_KNOWN_LOCATIONS = (
    "india",
    "bengaluru",
    "bangalore",
    "hyderabad",
    "pune",
    "mumbai",
    "delhi",
    "ncr",
    "gurgaon",
    "gurugram",
    "noida",
    "chennai",
    "kolkata",
    "united states",
    "usa",
    "san francisco",
    "new york",
    "nyc",
    "seattle",
    "austin",
    "boston",
    "united kingdom",
    "uk",
    "london",
    "canada",
    "toronto",
    "vancouver",
    "germany",
    "berlin",
    "munich",
    "singapore",
    "australia",
    "sydney",
    "melbourne",
    "dubai",
    "uae",
    "ireland",
    "dublin",
    "netherlands",
    "amsterdam",
    "europe",
    "worldwide",
)


@dataclass
class SearchQuery:
    raw_query: str
    role_terms: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    min_years: int | None = None
    max_years: int | None = None
    locations: list[str] = field(default_factory=list)
    countries: list[str] = field(default_factory=list)
    work_modes: list[str] = field(default_factory=list)
    seniority: list[str] = field(default_factory=list)
    employment_types: list[str] = field(default_factory=list)
    fts_terms: list[str] = field(default_factory=list)


def _unique_ci(items: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        cleaned = collapse_ws(item)
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            out.append(cleaned)
    return out


def parse_search_query(query: str) -> SearchQuery:
    """Parse a natural-language job query into structured filters and terms."""
    raw = collapse_ws(query)
    if not raw:
        return SearchQuery(raw_query="")

    # 1. Work modes
    work_modes: list[str] = []
    for pattern, mode in _WORK_MODE_PATTERNS:
        if pattern.search(raw):
            work_modes.append(mode)

    # 2. Seniority
    seniority: list[str] = []
    for pattern, level in _SENIORITY_PATTERNS:
        if pattern.search(raw):
            seniority.append(level)

    # 3. Employment type
    employment_types: list[str] = []
    emp = normalize_employment_type(raw)
    if emp:
        employment_types.append(emp)

    # 4. Experience range
    min_years: int | None = None
    max_years: int | None = None
    m_max = _EXP_MAX_RE.search(raw)
    if m_max:
        max_years = int(m_max.group(1))
    m_min = _EXP_MIN_RE.search(raw)
    if m_min:
        val = m_min.group(1) or m_min.group(2)
        if val is not None:
            min_years = int(val)
    m_range = _EXP_RANGE_RE.search(raw)
    if m_range:
        lo, hi = int(m_range.group(1)), int(m_range.group(2))
        if min_years is None:
            min_years = min(lo, hi)
        if max_years is None:
            max_years = max(lo, hi)
    if min_years is None and max_years is None:
        m_exact = _EXP_EXACT_RE.search(raw)
        if m_exact:
            max_years = int(m_exact.group(1))

    # 5. Locations & countries
    locations: list[str] = []
    countries: list[str] = []
    for m_loc in _IN_LOCATION_RE.finditer(raw):
        loc_phrase = collapse_ws(m_loc.group(1))
        if not loc_phrase:
            continue
        c = extract_country(loc_phrase)
        if c:
            countries.append(c)
            locations.append(loc_phrase)
        elif loc_phrase.casefold() not in _STOPWORDS:
            locations.append(loc_phrase)

    lowered = raw.casefold()
    for loc_token in _KNOWN_LOCATIONS:
        if re.search(rf"(?<![a-z0-9]){re.escape(loc_token)}(?![a-z0-9])", lowered):
            c = extract_country(loc_token)
            if c:
                countries.append(c)
            locations.append(loc_token.title() if len(loc_token) > 3 else loc_token.upper())

    locations = _unique_ci(locations)
    countries = _unique_ci(countries)

    # 6. Skills
    skills = extract_skills(raw, "")

    # 7. Role phrases (strip leading noise/seniority adjectives for cleaner matching)
    role_terms: list[str] = []
    noise_prefixes = {
        "find",
        "show",
        "search",
        "entry",
        "entry-level",
        "junior",
        "senior",
        "mid",
        "mid-level",
        "staff",
        "principal",
        "lead",
        "remote",
        "hybrid",
        "onsite",
        "on-site",
        "in",
        "for",
        "a",
        "an",
    }
    for m_role in _ROLE_PHRASE_RE.finditer(raw):
        words = [
            w
            for w in m_role.group(1).split()
            if w.casefold() not in noise_prefixes
        ]
        if words:
            phrase = " ".join(words).lower()
            role_terms.append(phrase)
            if len(words) > 1:
                role_terms.append(words[-1].lower())
    role_terms = _unique_ci(role_terms)

    # 8. FTS search terms (skills + role tokens + remaining meaningful non-location/non-noise words)
    location_words = {
        w.casefold() for loc in locations for w in re.findall(r"[a-zA-Z0-9]+", loc)
    }
    filter_words = {"remote", "hybrid", "onsite", "entry", "junior", "senior", "mid", "lead"}
    fts_terms: list[str] = []
    fts_terms.extend(skills)
    for role in role_terms:
        for tok in re.findall(r"[a-zA-Z0-9]+", role):
            if tok.casefold() not in _STOPWORDS:
                fts_terms.append(tok.lower())
    for tok in re.findall(r"[a-zA-Z0-9+#.]+", raw):
        low = tok.casefold().strip(".")
        if (
            not low
            or low.isdigit()
            or len(low) < 2
            or low in _STOPWORDS
            or low in location_words
            or low in filter_words
        ):
            continue
        fts_terms.append(low)
    fts_terms = _unique_ci(fts_terms)

    return SearchQuery(
        raw_query=raw,
        role_terms=role_terms,
        skills=skills,
        min_years=min_years,
        max_years=max_years,
        locations=locations,
        countries=countries,
        work_modes=_unique_ci(work_modes),
        seniority=_unique_ci(seniority),
        employment_types=_unique_ci(employment_types),
        fts_terms=fts_terms,
    )
