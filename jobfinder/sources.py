"""RSS/Atom job-feed ingestion."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

import feedparser
import requests

from .connectors.base import SourceConfig, SourceError
from .connectors.registry import fetch_source, load_sources
from .models import Job
from .normalize import (
    collapse_ws,
    fingerprint,
    normalize_url,
    parse_date,
    strip_html,
    truncate,
)

_COMPANY_PREFIX_RE = re.compile(r"^([^:]{2,40}):\s+(.+)$")
_REMOTE_RE = re.compile(r"\b(remote|anywhere|distributed)\b", re.I)
_JOB_TYPE_RE = re.compile(
    r"\b(full[\s-]?time|part[\s-]?time|contract|freelance|internship|temporary)\b", re.I
)
_USER_AGENT = "AIJobFinder/1.0 (+https://localhost; QA)"


@dataclass
class Feed:
    name: str
    url: str
    enabled: bool = True
    default_company: str = ""


def load_feeds(path: str | Path) -> list[Feed]:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Feeds file not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    raw_feeds = data.get("feeds", data) if isinstance(data, dict) else data
    feeds: list[Feed] = []
    for item in raw_feeds:
        if not isinstance(item, dict) or not item.get("url"):
            continue
        feeds.append(
            Feed(
                name=str(item.get("name") or item["url"]),
                url=str(item["url"]),
                enabled=bool(item.get("enabled", True)),
                default_company=str(item.get("default_company", "")),
            )
        )
    return [f for f in feeds if f.enabled]


def _extract_company(title: str, entry, feed: Feed) -> tuple[str, str]:
    company = collapse_ws(
        str(entry.get("company") or entry.get("author") or "")
    )
    clean_title = collapse_ws(title)
    if not company:
        match = _COMPANY_PREFIX_RE.match(clean_title)
        if match:
            candidate, remainder = match.group(1).strip(), match.group(2).strip()
            # Avoid treating "Remote: ..." / "Job: ..." prefixes as companies.
            if candidate.casefold() not in {
                "remote",
                "job",
                "jobs",
                "hiring",
                "full time",
                "part time",
                "contract",
            }:
                company, clean_title = candidate, remainder
    if not company:
        company = feed.default_company
    return company, clean_title


def _extract_location(entry, title: str) -> str:
    location = collapse_ws(
        str(entry.get("location") or entry.get("region") or "")
    )
    if not location:
        for tag in entry.get("tags", []) or []:
            term = collapse_ws(str(tag.get("term", "")))
            if term and _REMOTE_RE.search(term):
                location = term
                break
    if not location and _REMOTE_RE.search(title):
        location = "Remote"
    return location


def _extract_job_type(entry, description: str) -> str:
    direct = collapse_ws(str(entry.get("type") or ""))
    if direct and _JOB_TYPE_RE.fullmatch(direct):
        return direct.title()
    for tag in entry.get("tags", []) or []:
        term = collapse_ws(str(tag.get("term", "")))
        if _JOB_TYPE_RE.fullmatch(term):
            return term.title()
    match = _JOB_TYPE_RE.search(description[:600])
    return match.group(1).title() if match else ""


def parse_feed_bytes(content: bytes | str, feed: Feed) -> tuple[list[Job], SourceError | None]:
    parsed = feedparser.parse(content)
    entries = parsed.get("entries") or []
    if not entries:
        reason = "no entries"
        if parsed.get("bozo"):
            reason = f"malformed feed: {parsed.get('bozo_exception')}"
        return [], SourceError(feed.name, reason)

    jobs: list[Job] = []
    for entry in entries:
        raw_title = collapse_ws(str(entry.get("title") or ""))
        link = normalize_url(str(entry.get("link") or ""))
        if not raw_title or not link:
            continue
        company, title = _extract_company(raw_title, entry, feed)
        description = truncate(
            strip_html(str(entry.get("summary") or entry.get("description") or "")),
            8000,
        )
        location = _extract_location(entry, raw_title)
        job_type = _extract_job_type(entry, description)
        posted = parse_date(
            entry.get("published_parsed")
            or entry.get("updated_parsed")
            or entry.get("published")
            or entry.get("updated")
        )
        jobs.append(
            Job(
                title=title,
                url=link,
                company=company,
                location=location,
                source=feed.name,
                description=description,
                job_type=job_type,
                posted_at=posted,
                external_id=str(entry.get("id") or entry.get("guid") or link),
                fingerprint=fingerprint(title, company, location, link),
                raw={
                    "feed": feed.name,
                    "link": link,
                    "published": str(entry.get("published") or ""),
                },
            )
        )
    return jobs, None


def fetch_feed(
    session: requests.Session,
    feed: Feed,
    timeout: float = 20.0,
    max_bytes: int = 8_000_000,
) -> tuple[list[Job], SourceError | None]:
    try:
        with session.get(
            feed.url,
            timeout=timeout,
            headers={"User-Agent": _USER_AGENT, "Accept": "application/rss+xml, application/xml, text/xml, */*"},
            stream=True,
        ) as response:
            response.raise_for_status()
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_content(chunk_size=65536):
                total += len(chunk)
                if total > max_bytes:
                    return [], SourceError(feed.name, f"feed larger than {max_bytes} bytes; skipped")
                chunks.append(chunk)
        return parse_feed_bytes(b"".join(chunks), feed)
    except requests.RequestException as exc:
        return [], SourceError(feed.name, f"{type(exc).__name__}: {exc}")
    except Exception as exc:  # defensive: one bad feed must not stop the run
        return [], SourceError(feed.name, f"{type(exc).__name__}: {exc}")
