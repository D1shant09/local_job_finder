"""Teamtailor Career Site public RSS + JSON-LD connector."""

from __future__ import annotations

import json
import re
from urllib.parse import urlparse

import feedparser
import requests

from ..models import Job
from ..normalize import collapse_ws, fingerprint, normalize_url, parse_date, strip_html, truncate
from .base import (
    BaseConnector,
    FetchStats,
    SourceConfig,
    SourceError,
    humanize_slug,
    request_bytes_with_retry,
)

_LD_JSON_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.I | re.S,
)
_TEAMTAILOR_ID_RE = re.compile(r"/jobs/(\d+)")


def _extract_ld_job_posting(html_text: str) -> dict:
    for match in _LD_JSON_RE.finditer(html_text or ""):
        try:
            data = json.loads(match.group(1).strip())
        except json.JSONDecodeError:
            continue
        items = data if isinstance(data, list) else [data]
        for obj in items:
            if isinstance(obj, dict) and obj.get("@type") == "JobPosting":
                return obj
    return {}


class TeamtailorConnector(BaseConnector):
    """Fetch public job postings from Teamtailor career sites via public RSS/JSON-LD."""

    kind = "teamtailor"

    def _base_url(self) -> str:
        if self.source.url:
            parsed = urlparse(self.source.url)
            if parsed.scheme and parsed.netloc:
                return f"{parsed.scheme}://{parsed.netloc}"
        ident = (self.source.identifier or "").strip()
        if not ident:
            return ""
        if "." in ident:
            return f"https://{ident}" if "://" not in ident else ident.rstrip("/")
        return f"https://{ident}.teamtailor.com"

    def fetch(
        self,
        session: requests.Session,
        timeout: float = 20.0,
        max_bytes: int = 8_000_000,
    ) -> tuple[list[Job], SourceError | None]:
        base = self._base_url()
        if not base:
            return [], SourceError(
                self.source.name, "missing Teamtailor career site URL or identifier"
            )

        opts = self.source.options or {}
        rss_url = str(opts.get("rss_url") or f"{base}/jobs.rss")
        fetch_details = bool(opts.get("fetch_details", False))
        max_detail_fetches = max(0, int(opts.get("max_detail_fetches", 25)))
        max_retries = int(opts.get("max_retries", 2))
        rate_delay = float(opts.get("rate_limit_delay", 0.0))

        try:
            raw = request_bytes_with_retry(
                session,
                "GET",
                rss_url,
                timeout=timeout,
                max_bytes=max_bytes,
                headers={"Accept": "application/rss+xml, application/xml, text/xml, */*"},
                max_retries=max_retries,
                rate_limit_delay=rate_delay,
                sleep_fn=self.sleep_fn,
            )
        except requests.HTTPError as exc:
            status = getattr(exc.response, "status_code", None)
            return [], SourceError(
                self.source.name, f"Teamtailor endpoint returned HTTP {status}: {exc}"
            )
        except requests.RequestException as exc:
            return [], SourceError(self.source.name, f"{type(exc).__name__}: {exc}")
        except Exception as exc:
            return [], SourceError(self.source.name, f"{type(exc).__name__}: {exc}")

        parsed = feedparser.parse(raw)
        entries = parsed.get("entries") or []
        fstats = FetchStats(raw_count=len(entries))
        if not entries and parsed.get("bozo"):
            return [], SourceError(
                self.source.name, f"malformed Teamtailor feed: {parsed.get('bozo_exception')}"
            )

        feed_title = collapse_ws(str((parsed.get("feed") or {}).get("title") or ""))
        company = self.source.company or feed_title or humanize_slug(
            urlparse(base).hostname.split(".")[0] if urlparse(base).hostname else ""
        )

        jobs: list[Job] = []
        detail_count = 0
        for entry in entries:
            title = collapse_ws(str(entry.get("title") or ""))
            original_url = str(entry.get("link") or "").strip()
            canonical_url = normalize_url(original_url)
            if not title or not canonical_url:
                fstats.add_skip("missing_title_or_url")
                continue

            ld: dict = {}
            if fetch_details and detail_count < max_detail_fetches:
                detail_count += 1
                try:
                    page_bytes = request_bytes_with_retry(
                        session,
                        "GET",
                        canonical_url,
                        timeout=timeout,
                        max_bytes=max_bytes,
                        headers={"Accept": "text/html, */*"},
                        max_retries=0,
                        rate_limit_delay=rate_delay,
                        sleep_fn=self.sleep_fn,
                    )
                    ld = _extract_ld_job_posting(
                        page_bytes.decode("utf-8", errors="replace")
                    )
                except Exception:
                    ld = {}

            description = truncate(
                strip_html(
                    str(ld.get("description") or entry.get("summary") or entry.get("description") or "")
                ),
                8000,
            )
            location = collapse_ws(
                str(entry.get("tt_location") or entry.get("location") or "")
            )
            if not location and isinstance(ld.get("jobLocation"), dict):
                addr = (ld["jobLocation"].get("address") or {})
                if isinstance(addr, dict):
                    location = ", ".join(
                        collapse_ws(str(addr.get(k) or ""))
                        for k in ("addressLocality", "addressRegion", "addressCountry")
                        if addr.get(k)
                    )
            remote_status = collapse_ws(
                str(entry.get("tt_remotestatus") or entry.get("remote") or "")
            ).lower()
            work_mode = ""
            if "hybrid" in remote_status:
                work_mode = "hybrid"
            elif remote_status in {"fully", "remote", "true"} or ld.get("jobLocationType") == "TELECOMMUTE":
                work_mode = "remote"
                if "remote" not in location.casefold():
                    location = f"{location} (Remote)" if location else "Remote"

            m_id = _TEAMTAILOR_ID_RE.search(canonical_url)
            ext_id = m_id.group(1) if m_id else str(entry.get("id") or canonical_url)
            posted = parse_date(
                ld.get("datePosted")
                or entry.get("published_parsed")
                or entry.get("published")
            )
            emp_type = collapse_ws(str(ld.get("employmentType") or ""))

            jobs.append(
                Job(
                    title=title,
                    url=canonical_url,
                    company=company,
                    location=location,
                    source=self.source.name,
                    source_type="teamtailor",
                    description=description,
                    job_type=emp_type,
                    posted_at=posted,
                    external_id=ext_id,
                    fingerprint=fingerprint(title, company, location, canonical_url),
                    raw={
                        "source_type": "teamtailor",
                        "original_url": original_url,
                        "application_url": original_url,
                        "external_id": ext_id,
                        "work_mode": work_mode,
                    },
                )
            )
        fstats.parsed_count = len(jobs)
        self.last_stats = fstats
        return jobs, None
