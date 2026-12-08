"""Lever Postings API connector."""

from __future__ import annotations

import requests

from ..models import Job
from ..normalize import collapse_ws, fingerprint, normalize_url, parse_date, truncate
from .base import (
    BaseConnector,
    FetchStats,
    SourceConfig,
    SourceError,
    clean_html_text,
    extract_slug_from_url,
    humanize_slug,
    request_json_with_retry,
)

_DEFAULT_BASE_URL = "https://api.lever.co/v0/postings"
_EU_BASE_URL = "https://api.eu.lever.co/v0/postings"


def _format_salary(salary_range: dict | None) -> tuple[str, float | None, float | None, str]:
    if not isinstance(salary_range, dict):
        return "", None, None, ""
    raw_min = salary_range.get("min")
    raw_max = salary_range.get("max")
    currency = str(salary_range.get("currency") or "").strip().upper()
    interval = str(salary_range.get("interval") or "").strip()
    smin = float(raw_min) if isinstance(raw_min, (int, float)) else None
    smax = float(raw_max) if isinstance(raw_max, (int, float)) else None
    if smin is None and smax is None:
        return "", None, None, currency
    if smin is not None and smax is not None:
        span = f"{int(smin) if smin.is_integer() else smin}-{int(smax) if smax.is_integer() else smax}"
    elif smin is not None:
        span = f"{int(smin) if smin.is_integer() else smin}+"
    else:
        span = f"up to {int(smax) if smax.is_integer() else smax}"
    parts = [p for p in (currency, span, f"/ {interval}" if interval else "") if p]
    return " ".join(parts), smin, smax, currency


def _build_description(item: dict) -> str:
    sections: list[str] = []
    main = collapse_ws(str(item.get("descriptionPlain") or ""))
    if not main and item.get("description"):
        main = clean_html_text(str(item["description"]), limit=6000)
    if main:
        sections.append(main)

    for lst in item.get("lists") or []:
        if not isinstance(lst, dict):
            continue
        heading = collapse_ws(str(lst.get("text") or ""))
        body = clean_html_text(str(lst.get("content") or ""), limit=3000)
        if heading and body:
            sections.append(f"{heading}\n{body}")
        elif body:
            sections.append(body)

    additional = collapse_ws(str(item.get("additionalPlain") or ""))
    if not additional and item.get("additional"):
        additional = clean_html_text(str(item["additional"]), limit=2000)
    if additional:
        sections.append(additional)

    return truncate("\n\n".join(sections), 8000)


class LeverConnector(BaseConnector):
    """Fetch public job postings from Lever Postings API."""

    kind = "lever"

    def _site_slug(self) -> str:
        if self.source.identifier:
            return self.source.identifier
        return extract_slug_from_url(
            self.source.url, ("jobs.lever.co", "jobs.eu.lever.co")
        )

    def fetch(
        self,
        session: requests.Session,
        timeout: float = 20.0,
        max_bytes: int = 8_000_000,
    ) -> tuple[list[Job], SourceError | None]:
        slug = self._site_slug()
        if not slug:
            return [], SourceError(
                self.source.name, "missing Lever company identifier"
            )

        opts = self.source.options or {}
        default_base = (
            _EU_BASE_URL if str(opts.get("region") or "").lower() == "eu" else _DEFAULT_BASE_URL
        )
        base_url = str(opts.get("base_url") or default_base).rstrip("/")
        api_url = f"{base_url}/{slug}"

        try:
            data = request_json_with_retry(
                session,
                "GET",
                api_url,
                timeout=timeout,
                max_bytes=max_bytes,
                headers={"Accept": "application/json"},
                params={"mode": "json"},
                max_retries=int(opts.get("max_retries", 2)),
                rate_limit_delay=float(opts.get("rate_limit_delay", 0.0)),
                sleep_fn=self.sleep_fn,
            )
        except requests.HTTPError as exc:
            status = getattr(exc.response, "status_code", None)
            if status == 404:
                return [], SourceError(
                    self.source.name, f"Lever site {slug!r} not found (404)"
                )
            return [], SourceError(self.source.name, f"HTTPError: {exc}")
        except requests.RequestException as exc:
            return [], SourceError(self.source.name, f"{type(exc).__name__}: {exc}")
        except Exception as exc:
            return [], SourceError(self.source.name, f"{type(exc).__name__}: {exc}")

        if not isinstance(data, list):
            return [], SourceError(
                self.source.name, "unexpected Lever API response shape"
            )

        company = self.source.company or humanize_slug(slug)
        fstats = FetchStats(raw_count=len(data))
        jobs: list[Job] = []
        for item in data:
            if not isinstance(item, dict):
                fstats.add_skip("invalid_item")
                continue
            title = collapse_ws(str(item.get("text") or ""))
            original_url = str(
                item.get("hostedUrl") or item.get("applyUrl") or ""
            ).strip()
            application_url = str(item.get("applyUrl") or original_url).strip()
            canonical_url = normalize_url(original_url)
            if not title or not canonical_url:
                fstats.add_skip("missing_title_or_url")
                continue

            categories = item.get("categories") or {}
            if not isinstance(categories, dict):
                categories = {}
            location = collapse_ws(str(categories.get("location") or ""))
            if not location and isinstance(categories.get("allLocations"), list):
                location = ", ".join(
                    collapse_ws(str(loc)) for loc in categories["allLocations"] if loc
                )

            workplace_type = collapse_ws(str(item.get("workplaceType") or "")).lower()
            if workplace_type == "remote" and "remote" not in location.casefold():
                location = f"{location} (Remote)" if location else "Remote"

            job_type = collapse_ws(str(categories.get("commitment") or ""))
            created_ms = item.get("createdAt")
            posted = (
                parse_date(created_ms / 1000.0)
                if isinstance(created_ms, (int, float))
                else parse_date(created_ms)
            )
            salary_text, salary_min, salary_max, currency = _format_salary(
                item.get("salaryRange")
            )
            description = _build_description(item)
            ext_id = str(item.get("id") or "").strip()

            jobs.append(
                Job(
                    title=title,
                    url=canonical_url,
                    company=company,
                    location=location,
                    source=self.source.name,
                    description=description,
                    job_type=job_type,
                    salary=salary_text,
                    posted_at=posted,
                    external_id=ext_id or canonical_url,
                    fingerprint=fingerprint(title, company, location, canonical_url),
                    raw={
                        "source_type": "lever",
                        "board": slug,
                        "original_url": original_url,
                        "application_url": application_url,
                        "external_id": ext_id,
                        "work_mode": workplace_type,
                        "salary_min": salary_min,
                        "salary_max": salary_max,
                        "currency": currency,
                        "categories": categories,
                    },
                )
            )
        fstats.parsed_count = len(jobs)
        self.last_stats = fstats
        return jobs, None
