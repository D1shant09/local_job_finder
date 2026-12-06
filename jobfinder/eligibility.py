"""Deterministic eligibility filtering.

The LLM is used for ranking, never as the only gate: these rules are cheap,
explainable and testable. A job must pass here before it is scored or synced.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from .models import Decision, Job
from .normalize import is_remote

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

_LOCATION_ALIASES = {
    "us": ("us", "u.s.", "usa", "united states", "america"),
    "usa": ("us", "u.s.", "usa", "united states", "america"),
    "uk": ("uk", "u.k.", "united kingdom", "britain", "england"),
    "eu": ("eu", "europe", "european union"),
    "india": ("india", "ind", "bharat"),
    "remote": ("remote", "anywhere", "worldwide", "global", "distributed"),
    "worldwide": ("remote", "anywhere", "worldwide", "global"),
}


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


def _location_matches(location: str, allowed: list[str]) -> bool:
    if not allowed:
        return True
    loc = (location or "").casefold().strip()
    if not loc:
        # Unknown location: be permissive rather than silently dropping jobs.
        return True
    if is_remote(loc) and any("remote" in a or "worldwide" in a for a in allowed):
        return True
    for wanted in allowed:
        w = wanted.casefold().strip()
        tokens = _LOCATION_ALIASES.get(w, (w,))
        if any(token in loc for token in tokens):
            return True
    return False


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
    blocked = [
        kw
        for kw in getattr(settings, "title_blocklist", [])
        if kw and _word_pattern(kw).search(title)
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

    if not _location_matches(job.location, getattr(settings, "allowed_locations", [])):
        reasons.append(f"location not allowed: {job.location}")

    return Decision(not reasons, reasons)
