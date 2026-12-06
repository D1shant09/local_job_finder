"""Deterministic eligibility filtering.

The LLM is used for ranking, never as the only gate: these rules are cheap,
explainable and testable. A job must pass here before it is scored or synced.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from .models import Decision, Job
from .normalize import extract_country, is_remote

# Lower bounds of stated experience requirements.
_YEARS_PATTERNS = (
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

_ENTRY_SIGNALS = (
    "junior",
    "entry level",
    "entry-level",
    "graduate",
    "intern",
    "internship",
    "trainee",
    "apprentice",
    "fresher",
    "associate",
)
_SENIOR_SIGNALS = (
    "senior",
    "sr.",
    "staff",
    "principal",
    "director",
    "vp",
    "vice president",
    "head of",
    "manager",
    "architect",
    "distinguished",
    "fellow",
)

_GRADE_BLIND_RE = re.compile(
    r"\b(member\s+of\s+technical\s+staff|lead\s+generation|"
    r"(?:assistant|associate)\s+vice\s+president)\b",
    re.I,
)

_LOCATION_ALIASES = {
    "us": ("us", "u.s.", "usa", "united states", "america"),
    "usa": ("us", "u.s.", "usa", "united states", "america"),
    "uk": ("uk", "u.k.", "united kingdom", "britain", "england"),
    "eu": ("eu", "europe", "european union"),
    "india": ("india", "ind", "bharat"),
    "remote": ("remote", "anywhere", "worldwide", "global", "distributed"),
    "worldwide": ("remote", "anywhere", "worldwide", "global"),
}

_GLOBAL_EXPLICIT_RE = re.compile(
    r"\b(worldwide|anywhere\s+in\s+the\s+world|global\s+remote|remote\s*[-–/]\s*global|"
    r"work\s+from\s+anywhere(?:\s+in\s+the\s+world)?)\b",
    re.I,
)
_US_RESTRICTION_RE = re.compile(
    r"(?:\bU\.\s*S\.\s*(?:-?\s*based|only|various\s+locations|residents?)?\b|"
    r"\b(?:US|USA|United\s+States)\s*(?:-?\s*based|only|residents?)\b)",
)
_ANCHORED_LOC_RE = re.compile(
    r"(?:^|\n)\s*(?:location|region|based\s+in|must\s+be\s+(?:located|based)\s+in|"
    r"candidates?\s+(?:based|located)\s+in|authorized\s+to\s+work\s+in)\s*:?\s*([^\n.;]{2,60})",
    re.I,
)


def _word_pattern(keyword: str) -> re.Pattern[str]:
    escaped = re.escape(keyword.strip())
    return re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", re.I)


def required_years(text: str) -> int | None:
    """Smallest explicitly required years of experience, if stated."""
    lowered = (text or "").casefold()
    matches: list[int] = []
    for pattern in _YEARS_PATTERNS:
        for m in pattern.finditer(lowered):
            # Bare "5-10 years" can describe company history, not the role.
            # Require experience context for the two generic patterns.
            if pattern in _YEARS_PATTERNS[:2]:
                window = lowered[max(0, m.start() - 60) : m.end() + 60]
                if not any(
                    token in window
                    for token in ("experience", "exp.", "background", "working with")
                ):
                    continue
            try:
                matches.append(int(m.group(1)))
            except (TypeError, ValueError):
                continue
    if not matches:
        return None
    return min(matches)


def _country_in_allowed(country_name: str, allowed_lower: list[str]) -> bool:
    if not country_name:
        return False
    c_low = country_name.casefold().strip()
    for wanted in allowed_lower:
        if wanted in {"remote", "worldwide", "global", "anywhere"}:
            continue
        aliases = _LOCATION_ALIASES.get(wanted, (wanted,))
        if c_low == wanted or any(a == c_low for a in aliases):
            return True
    return False


def _restricted_country(job: Job) -> str:
    """Detect an explicit country restriction from location, title, or anchored desc."""
    if job.country and job.country != "Global":
        return job.country
    loc_country = extract_country(job.location or "")
    if loc_country and loc_country != "Global":
        return loc_country
    title = job.title or ""
    if _US_RESTRICTION_RE.search(title):
        return "United States"
    title_country = extract_country(title)
    if title_country and title_country != "Global":
        return title_country
    head = (job.description or "")[:600]
    if _US_RESTRICTION_RE.search(head):
        return "United States"
    for m in _ANCHORED_LOC_RE.finditer(head):
        c = extract_country(m.group(1))
        if c and c != "Global":
            return c
    return ""


def _matches_specific_allowed(text: str, allowed_lower: list[str]) -> bool:
    low = (text or "").casefold()
    inferred_country = extract_country(text)
    if inferred_country and _country_in_allowed(inferred_country, allowed_lower):
        return True
    for wanted in allowed_lower:
        if wanted in {"remote", "worldwide", "global", "anywhere"}:
            continue
        tokens = _LOCATION_ALIASES.get(wanted, (wanted,))
        if any(_word_pattern(tok).search(low) for tok in tokens):
            return True
    return False


def _check_location(
    job: Job, allowed: list[str], strict: bool = False
) -> tuple[bool, str]:
    if not allowed:
        return True, ""

    allowed_lower = [a.casefold().strip() for a in allowed if str(a).strip()]
    if not allowed_lower:
        return True, ""

    specific_countries = [
        a for a in allowed_lower if a not in {"remote", "worldwide", "global", "anywhere"}
    ]
    allows_remote = any("remote" in a or "worldwide" in a or "global" in a for a in allowed_lower)
    allows_global = any(a in {"worldwide", "global", "anywhere"} for a in allowed_lower)

    # 1. Reject postings explicitly restricted to a country outside allowed_locations
    #    (e.g., "London (Remote)", "United States (Remote)", "Remote, U.S. Various Locations").
    restricted = _restricted_country(job)
    if restricted:
        if _country_in_allowed(restricted, allowed_lower):
            return True, ""
        return False, f"location not allowed: {job.location or restricted} ({restricted})"

    loc = (job.location or "").strip()
    title_and_desc = f"{job.title or ''}\n{(job.description or '')[:1000]}"

    # 2. Empty location
    if not loc:
        if not strict:
            return True, ""
        if _matches_specific_allowed(title_and_desc, allowed_lower) or (
            allows_remote and _GLOBAL_EXPLICIT_RE.search(title_and_desc)
        ):
            return True, ""
        return False, "missing location (strict mode)"

    # 3. Specific allowed country/city match in location
    if _matches_specific_allowed(loc, allowed_lower):
        return True, ""

    # 4. Remote location without a country restriction
    if is_remote(loc) and allows_remote:
        if not strict or not specific_countries or allows_global:
            return True, ""
        if (
            job.country == "Global"
            or _GLOBAL_EXPLICIT_RE.search(f"{loc}\n{title_and_desc}")
            or _matches_specific_allowed(title_and_desc, allowed_lower)
        ):
            return True, ""
        return (
            False,
            f"remote location does not specify an allowed region (strict mode): {job.location}",
        )

    return False, f"location not allowed: {job.location}"


def _location_matches(location: str, allowed: list[str]) -> bool:
    ok, _ = _check_location(Job(title="", location=location), allowed, strict=False)
    return ok


def _too_old(posted_at: str | None, max_age_days: int, today: date) -> bool:
    if not posted_at or max_age_days <= 0:
        return False
    try:
        posted = datetime.strptime(posted_at, "%Y-%m-%d").date()
    except ValueError:
        return False
    return posted < today - timedelta(days=max_age_days)


def evaluate(job: Job, settings, today: date | None = None) -> Decision:
    """Apply hard eligibility rules and return an explainable decision."""
    reasons: list[str] = []
    today = today or date.today()

    if not (job.title or "").strip():
        return Decision(False, ["missing job title"])
    if not (job.url or "").strip() and not (job.description or "").strip():
        return Decision(False, ["missing URL and description"])

    haystack = " ".join(
        filter(None, [job.title, job.company, job.location, job.description])
    )
    lowered = haystack.casefold()

    for company in getattr(settings, "blocked_companies", []):
        if company and company.casefold() in (job.company or "").casefold():
            reasons.append(f"blocked company: {company}")

    title = job.title or ""
    clean_title = _GRADE_BLIND_RE.sub(" ", title)
    blocked = [
        kw
        for kw in getattr(settings, "title_blocklist", [])
        if kw and _word_pattern(kw).search(clean_title)
    ]
    if blocked:
        entry = any(signal in title.casefold() for signal in _ENTRY_SIGNALS)
        senior = any(signal in title.casefold() for signal in _SENIOR_SIGNALS)
        if not entry or senior:
            reasons.append(f"seniority too high: {', '.join(blocked)}")

    years = required_years(f"{job.title}\n{(job.description or '')[:2000]}")
    max_years = int(getattr(settings, "max_years_experience", 2))
    if years is not None and years > max_years:
        reasons.append(f"requires {years}+ years experience (max {max_years})")

    if _too_old(job.posted_at, int(getattr(settings, "max_age_days", 30)), today):
        reasons.append(f"older than {settings.max_age_days} days")

    loc_ok, loc_reason = _check_location(
        job,
        getattr(settings, "allowed_locations", []),
        strict=bool(getattr(settings, "strict_location", False)),
    )
    if not loc_ok:
        reasons.append(loc_reason)

    return Decision(not reasons, reasons)
