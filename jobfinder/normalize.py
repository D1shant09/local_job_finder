"""Text, URL and identity normalization helpers."""

from __future__ import annotations

import hashlib
import html
import re
import time
from datetime import date, datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_WS_RE = re.compile(r"\s+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

_TRACKING_PARAMS = {
    "fbclid",
    "gclid",
    "gh_src",
    "igshid",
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
_TRACKING_PREFIXES = ("utm_", "pk_", "mtm_")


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
    # Collapse horizontal whitespace but preserve paragraph breaks.
    lines = [collapse_ws(line) for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def truncate(value: str, limit: int) -> str:
    value = value or ""
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)].rstrip() + "…"


def normalize_url(url: str) -> str:
    """Canonicalize a URL for deduplication.

    Removes tracking parameters, fragments, default ports and trailing
    slashes. The original URL is kept separately on the Job for the user.
    """
    url = (url or "").strip()
    if not url:
        return ""
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        url = "https://" + url
    try:
        parts = urlsplit(url)
    except ValueError:
        return url

    scheme = (parts.scheme or "https").lower()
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
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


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
        # Common ISO forms first.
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
    return "remote" in (location or "").casefold() or "anywhere" in (location or "").casefold()
