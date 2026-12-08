"""Ashby Job Posting API connector."""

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

_DEFAULT_BASE_URL = "https://api.ashbyhq.com/posting-api/job-board"

_EMPLOYMENT_TYPE_MAP = {
    "fulltime": "Full-time",
    "full_time": "Full-time",
    "full-time": "Full-time",
    "parttime": "Part-time",
    "part_time": "Part-time",
    "part-time": "Part-time",
    "intern": "Internship",
    "internship": "Internship",
    "contract": "Contract",
    "contractor": "Contract",
    "temporary": "Temporary",
}


def _extract_compensation(comp: dict | None) -> tuple[str, float | None, float | None, str]:
    if not isinstance(comp, dict):
        return "", None, None, ""
    summary = collapse_ws(str(comp.get("compensationTierSummary") or ""))
    smin: float | None = None
    smax: float | None = None
    currency = ""

    def _consume(components: list) -> None:
        nonlocal smin, smax, currency
        for component in components:
            if not isinstance(component, dict):
                continue
            ctype = str(component.get("compensationType") or "").strip().lower()
            if ctype and ctype != "salary":
                continue
            c_min = component.get("minValue")
            c_max = component.get("maxValue")
            if isinstance(c_min, (int, float)):
                smin = float(c_min) if smin is None else min(smin, float(c_min))
            if isinstance(c_max, (int, float)):
                smax = float(c_max) if smax is None else max(smax, float(c_max))
            if not currency and component.get("currencyCode"):
                currency = str(component["currencyCode"]).strip().upper()

    _consume(comp.get("summaryComponents") or [])
    if smin is None and smax is None:
        for tier in comp.get("compensationTiers") or []:
            if isinstance(tier, dict):
                _consume(tier.get("components") or [])
                if smin is not None or smax is not None:
                    break
    return summary, smin, smax, currency


class AshbyConnector(BaseConnector):
    """Fetch public job postings from Ashby Job Posting API."""

    kind = "ashby"

    def _board_name(self) -> str:
        if self.source.identifier:
            return self.source.identifier
        return extract_slug_from_url(self.source.url, ("jobs.ashbyhq.com",))

    def fetch(
        self,
        session: requests.Session,
        timeout: float = 20.0,
        max_bytes: int = 8_000_000,
    ) -> tuple[list[Job], SourceError | None]:
        board = self._board_name()
        if not board:
            return [], SourceError(
                self.source.name, "missing Ashby job board identifier"
            )

        opts = self.source.options or {}
        base_url = str(opts.get("base_url") or _DEFAULT_BASE_URL).rstrip("/")
        api_url = f"{base_url}/{board}"
        include_comp = "true" if opts.get("include_compensation", True) else "false"

        try:
            data = request_json_with_retry(
                session,
                "GET",
                api_url,
                timeout=timeout,
                max_bytes=max_bytes,
                headers={"Accept": "application/json"},
                params={"includeCompensation": include_comp},
                max_retries=int(opts.get("max_retries", 2)),
                rate_limit_delay=float(opts.get("rate_limit_delay", 0.0)),
                sleep_fn=self.sleep_fn,
            )
        except requests.HTTPError as exc:
            status = getattr(exc.response, "status_code", None)
            if status == 404:
                return [], SourceError(
                    self.source.name, f"Ashby board {board!r} not found (404)"
                )
            return [], SourceError(self.source.name, f"HTTPError: {exc}")
        except requests.RequestException as exc:
            return [], SourceError(self.source.name, f"{type(exc).__name__}: {exc}")
        except Exception as exc:
            return [], SourceError(self.source.name, f"{type(exc).__name__}: {exc}")

        if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
            return [], SourceError(
                self.source.name, "unexpected Ashby API response shape"
            )

        company = (
            self.source.company
            or collapse_ws(str(data.get("organizationName") or ""))
            or humanize_slug(board)
        )
        fstats = FetchStats(raw_count=len(data["jobs"]))
        jobs: list[Job] = []
        for item in data["jobs"]:
            if not isinstance(item, dict):
                fstats.add_skip("invalid_item")
                continue
            if item.get("isListed") is False:
                fstats.add_skip("unlisted")
                continue

            title = collapse_ws(str(item.get("title") or ""))
            original_url = str(
                item.get("jobUrl") or item.get("applyUrl") or ""
            ).strip()
            application_url = str(item.get("applyUrl") or original_url).strip()
            canonical_url = normalize_url(original_url)
            if not title or not canonical_url:
                fstats.add_skip("missing_title_or_url")
                continue

            location = collapse_ws(str(item.get("location") or ""))
            is_remote = bool(item.get("isRemote"))
            workplace = collapse_ws(str(item.get("workplaceType") or "")).lower()
            # Ashby sets isRemote=True on hybrid roles too; only tag Remote when not Hybrid/OnSite.
            if (workplace == "remote" or (not workplace and is_remote)) and "remote" not in location.casefold():
                location = f"{location} (Remote)" if location else "Remote"

            address_country = ""
            addr = item.get("address")
            if isinstance(addr, dict):
                postal = addr.get("postalAddress")
                if isinstance(postal, dict):
                    address_country = collapse_ws(str(postal.get("addressCountry") or ""))

            raw_emp = collapse_ws(str(item.get("employmentType") or ""))
            job_type = _EMPLOYMENT_TYPE_MAP.get(raw_emp.lower(), raw_emp)

            description = collapse_ws(str(item.get("descriptionPlain") or ""))
            if not description and item.get("descriptionHtml"):
                description = clean_html_text(str(item["descriptionHtml"]), limit=8000)
            else:
                description = truncate(description, 8000)

            posted = parse_date(item.get("publishedAt"))
            salary_text, salary_min, salary_max, currency = _extract_compensation(
                item.get("compensation")
            )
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
                        "source_type": "ashby",
                        "board": board,
                        "original_url": original_url,
                        "application_url": application_url,
                        "external_id": ext_id,
                        "work_mode": workplace or ("remote" if is_remote else ""),
                        "is_remote": is_remote,
                        "address_country": address_country,
                        "department": item.get("department"),
                        "team": item.get("team"),
                        "salary_min": salary_min,
                        "salary_max": salary_max,
                        "currency": currency,
                    },
                )
            )
        fstats.parsed_count = len(jobs)
        self.last_stats = fstats
        return jobs, None
