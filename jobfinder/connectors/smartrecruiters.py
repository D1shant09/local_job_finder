"""SmartRecruiters Public Postings API connector."""

from __future__ import annotations

import requests

from ..models import Job
from ..normalize import collapse_ws, fingerprint, normalize_url, parse_date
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

_DEFAULT_BASE_URL = "https://api.smartrecruiters.com/v1/companies"

_SENIORITY_MAP = {
    "internship": "intern",
    "entry_level": "entry",
    "associate": "mid",
    "mid_senior_level": "senior",
    "director": "lead",
    "executive": "lead",
}


def _extract_detail_description(detail: dict) -> str:
    job_ad = detail.get("jobAd") or {}
    sections = job_ad.get("sections") or {}
    if not isinstance(sections, dict):
        return ""
    parts: list[str] = []
    for key in ("companyDescription", "jobDescription", "qualifications", "additionalInformation"):
        sec = sections.get(key)
        if isinstance(sec, dict) and sec.get("text"):
            title = collapse_ws(str(sec.get("title") or ""))
            body = clean_html_text(str(sec.get("text") or ""), limit=4000)
            if body:
                parts.append(f"{title}\n{body}" if title else body)
    return "\n\n".join(parts)[:8000]


class SmartRecruitersConnector(BaseConnector):
    """Fetch public postings from the SmartRecruiters v1 API."""

    kind = "smartrecruiters"

    def _company_id(self) -> str:
        if self.source.identifier:
            return self.source.identifier
        return extract_slug_from_url(self.source.url, ("jobs.smartrecruiters.com",))

    def fetch(
        self,
        session: requests.Session,
        timeout: float = 20.0,
        max_bytes: int = 8_000_000,
    ) -> tuple[list[Job], SourceError | None]:
        board = self._company_id()
        if not board:
            return [], SourceError(
                self.source.name, "missing SmartRecruiters company identifier"
            )

        opts = self.source.options or {}
        base_url = str(opts.get("base_url") or _DEFAULT_BASE_URL).rstrip("/")
        list_url = f"{base_url}/{board}/postings"
        page_size = max(1, min(100, int(opts.get("page_size", 100))))
        max_pages = max(1, int(opts.get("max_pages", 5)))
        fetch_details = bool(opts.get("fetch_details", True))
        max_detail_fetches = max(0, int(opts.get("max_detail_fetches", 50)))
        max_retries = int(opts.get("max_retries", 2))
        rate_delay = float(opts.get("rate_limit_delay", 0.0))

        postings: list[dict] = []
        offset = 0
        for _ in range(max_pages):
            try:
                data = request_json_with_retry(
                    session,
                    "GET",
                    list_url,
                    timeout=timeout,
                    max_bytes=max_bytes,
                    headers={"Accept": "application/json"},
                    params={"limit": page_size, "offset": offset},
                    max_retries=max_retries,
                    rate_limit_delay=rate_delay,
                    sleep_fn=self.sleep_fn,
                )
            except requests.HTTPError as exc:
                status = getattr(exc.response, "status_code", None)
                if status == 404:
                    return [], SourceError(
                        self.source.name,
                        f"SmartRecruiters company {board!r} not found (404)",
                    )
                return [], SourceError(self.source.name, f"HTTPError: {exc}")
            except requests.RequestException as exc:
                return [], SourceError(self.source.name, f"{type(exc).__name__}: {exc}")
            except Exception as exc:
                return [], SourceError(self.source.name, f"{type(exc).__name__}: {exc}")

            if not isinstance(data, dict) or not isinstance(data.get("content"), list):
                return [], SourceError(
                    self.source.name, "unexpected SmartRecruiters API response shape"
                )
            batch = [p for p in data["content"] if isinstance(p, dict)]
            postings.extend(batch)
            total = int(data.get("totalFound") or 0)
            offset += len(batch)
            if not batch or (total and offset >= total) or len(batch) < page_size:
                break

        company = self.source.company or humanize_slug(board)
        fstats = FetchStats(raw_count=len(postings))
        jobs: list[Job] = []
        detail_count = 0

        for item in postings:
            ext_id = str(item.get("id") or "").strip()
            title = collapse_ws(str(item.get("name") or ""))
            if not title or not ext_id:
                fstats.add_skip("missing_title_or_id")
                continue

            detail: dict = {}
            if fetch_details and detail_count < max_detail_fetches:
                detail_count += 1
                try:
                    resp = request_json_with_retry(
                        session,
                        "GET",
                        f"{list_url}/{ext_id}",
                        timeout=timeout,
                        max_bytes=max_bytes,
                        headers={"Accept": "application/json"},
                        max_retries=max_retries,
                        rate_limit_delay=rate_delay,
                        sleep_fn=self.sleep_fn,
                    )
                    if isinstance(resp, dict):
                        detail = resp
                except Exception:
                    detail = {}

            default_url = f"https://jobs.smartrecruiters.com/{board}/{ext_id}"
            original_url = str(detail.get("postingUrl") or default_url).strip()
            application_url = str(detail.get("applyUrl") or original_url).strip()
            canonical_url = normalize_url(original_url)
            if not canonical_url:
                fstats.add_skip("invalid_url")
                continue

            loc = item.get("location") or {}
            if not isinstance(loc, dict):
                loc = {}
            loc_parts = [
                collapse_ws(str(loc.get(k) or ""))
                for k in ("city", "region", "country")
                if loc.get(k)
            ]
            location = ", ".join(loc_parts)
            is_remote = bool(loc.get("remote"))
            is_hybrid = bool(loc.get("hybrid"))
            work_mode = "hybrid" if is_hybrid else ("remote" if is_remote else "")
            if work_mode == "remote" and "remote" not in location.casefold():
                location = f"{location} (Remote)" if location else "Remote"
            elif work_mode == "hybrid" and "hybrid" not in location.casefold():
                location = f"{location} (Hybrid)" if location else "Hybrid"

            emp_obj = item.get("typeOfEmployment") or {}
            job_type = collapse_ws(
                str(emp_obj.get("label") if isinstance(emp_obj, dict) else "")
            )
            exp_obj = item.get("experienceLevel") or {}
            exp_id = str(exp_obj.get("id") if isinstance(exp_obj, dict) else "").lower()
            experience_level = _SENIORITY_MAP.get(exp_id, "")

            comp_obj = item.get("company") or {}
            job_company = (
                collapse_ws(str(comp_obj.get("name") or ""))
                if isinstance(comp_obj, dict)
                else ""
            ) or company

            description = _extract_detail_description(detail) if detail else ""
            posted = parse_date(item.get("releasedDate"))

            jobs.append(
                Job(
                    title=title,
                    url=canonical_url,
                    company=job_company,
                    location=location,
                    source=self.source.name,
                    source_type="smartrecruiters",
                    description=description,
                    job_type=job_type,
                    experience_level=experience_level,
                    posted_at=posted,
                    external_id=ext_id,
                    fingerprint=fingerprint(title, job_company, location, canonical_url),
                    raw={
                        "source_type": "smartrecruiters",
                        "board": board,
                        "original_url": original_url,
                        "application_url": application_url,
                        "external_id": ext_id,
                        "work_mode": work_mode,
                        "address_country": str(loc.get("country") or "").upper(),
                    },
                )
            )
        fstats.parsed_count = len(jobs)
        self.last_stats = fstats
        return jobs, None
