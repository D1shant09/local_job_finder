"""Recruitee Public Offers API connector."""

from __future__ import annotations

from urllib.parse import urlparse

import requests

from ..models import Job
from ..normalize import collapse_ws, fingerprint, normalize_url, parse_date
from .base import (
    BaseConnector,
    FetchStats,
    SourceConfig,
    SourceError,
    clean_html_text,
    humanize_slug,
    request_json_with_retry,
)

_EMPLOYMENT_MAP = {
    "fulltime": "Full-time",
    "full_time": "Full-time",
    "parttime": "Part-time",
    "part_time": "Part-time",
    "internship": "Internship",
    "intern": "Internship",
    "freelance": "Freelance",
    "contract": "Contract",
    "temporary": "Temporary",
}


def _parse_salary(salary: dict | None) -> tuple[str, float | None, float | None, str]:
    if not isinstance(salary, dict):
        return "", None, None, ""
    currency = str(salary.get("currency") or "").strip().upper()
    period = str(salary.get("period") or "").strip()
    try:
        smin = float(salary["min"]) if salary.get("min") not in (None, "") else None
    except (TypeError, ValueError):
        smin = None
    try:
        smax = float(salary["max"]) if salary.get("max") not in (None, "") else None
    except (TypeError, ValueError):
        smax = None
    if smin is None and smax is None:
        return "", None, None, currency
    if smin is not None and smax is not None:
        span = f"{int(smin) if smin.is_integer() else smin}-{int(smax) if smax.is_integer() else smax}"
    elif smin is not None:
        span = f"{int(smin) if smin.is_integer() else smin}+"
    else:
        span = f"up to {int(smax) if smax.is_integer() else smax}"
    text = " ".join(p for p in (currency, span, f"/ {period}" if period else "") if p)
    return text, smin, smax, currency


class RecruiteeConnector(BaseConnector):
    """Fetch public offers from Recruitee's public offers API."""

    kind = "recruitee"

    def _board_slug(self) -> str:
        if self.source.identifier:
            return self.source.identifier
        if self.source.url:
            host = (urlparse(self.source.url).hostname or "").lower()
            if host.endswith(".recruitee.com"):
                return host.split(".", 1)[0]
        return ""

    def fetch(
        self,
        session: requests.Session,
        timeout: float = 20.0,
        max_bytes: int = 8_000_000,
    ) -> tuple[list[Job], SourceError | None]:
        slug = self._board_slug()
        if not slug:
            return [], SourceError(
                self.source.name, "missing Recruitee board identifier"
            )

        opts = self.source.options or {}
        base_url = str(opts.get("base_url") or f"https://{slug}.recruitee.com").rstrip("/")
        api_url = f"{base_url}/api/offers/"

        try:
            data = request_json_with_retry(
                session,
                "GET",
                api_url,
                timeout=timeout,
                max_bytes=max_bytes,
                headers={"Accept": "application/json"},
                max_retries=int(opts.get("max_retries", 2)),
                rate_limit_delay=float(opts.get("rate_limit_delay", 0.0)),
                sleep_fn=self.sleep_fn,
            )
        except requests.HTTPError as exc:
            status = getattr(exc.response, "status_code", None)
            if status == 404:
                return [], SourceError(
                    self.source.name, f"Recruitee board {slug!r} not found (404)"
                )
            return [], SourceError(self.source.name, f"HTTPError: {exc}")
        except requests.RequestException as exc:
            return [], SourceError(self.source.name, f"{type(exc).__name__}: {exc}")
        except Exception as exc:
            return [], SourceError(self.source.name, f"{type(exc).__name__}: {exc}")

        if not isinstance(data, dict) or not isinstance(data.get("offers"), list):
            return [], SourceError(
                self.source.name, "unexpected Recruitee API response shape"
            )

        company = self.source.company or humanize_slug(slug)
        fstats = FetchStats(raw_count=len(data["offers"]))
        jobs: list[Job] = []
        for item in data["offers"]:
            if not isinstance(item, dict):
                fstats.add_skip("invalid_item")
                continue
            title = collapse_ws(str(item.get("title") or ""))
            original_url = str(item.get("careers_url") or "").strip()
            application_url = str(
                item.get("careers_apply_url") or original_url
            ).strip()
            canonical_url = normalize_url(original_url)
            if not title or not canonical_url:
                fstats.add_skip("missing_title_or_url")
                continue

            location = collapse_ws(str(item.get("location") or ""))
            is_remote = bool(item.get("remote"))
            is_hybrid = bool(item.get("hybrid"))
            work_mode = "hybrid" if is_hybrid else ("remote" if is_remote else "")
            if work_mode == "remote" and "remote" not in location.casefold():
                location = f"{location} (Remote)" if location else "Remote"
            elif work_mode == "hybrid" and "hybrid" not in location.casefold():
                location = f"{location} (Hybrid)" if location else "Hybrid"

            desc_html = f"{item.get('description') or ''}\n{item.get('requirements') or ''}"
            description = clean_html_text(desc_html, limit=8000)
            emp_code = str(item.get("employment_type_code") or "").strip().lower()
            job_type = _EMPLOYMENT_MAP.get(emp_code, collapse_ws(emp_code))
            posted = parse_date(item.get("created_at") or item.get("published_at"))
            salary_text, salary_min, salary_max, currency = _parse_salary(
                item.get("salary")
            )
            ext_id = str(item.get("id") or "").strip()

            jobs.append(
                Job(
                    title=title,
                    url=canonical_url,
                    company=company,
                    location=location,
                    source=self.source.name,
                    source_type="recruitee",
                    description=description,
                    job_type=job_type,
                    salary=salary_text,
                    salary_min=salary_min,
                    salary_max=salary_max,
                    currency=currency,
                    posted_at=posted,
                    external_id=ext_id or canonical_url,
                    fingerprint=fingerprint(title, company, location, canonical_url),
                    raw={
                        "source_type": "recruitee",
                        "board": slug,
                        "original_url": original_url,
                        "application_url": application_url,
                        "external_id": ext_id,
                        "work_mode": work_mode,
                        "address_country": str(item.get("country_code") or "").upper(),
                        "salary_min": salary_min,
                        "salary_max": salary_max,
                        "currency": currency,
                    },
                )
            )
        fstats.parsed_count = len(jobs)
        self.last_stats = fstats
        return jobs, None
