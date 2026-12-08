"""Greenhouse Job Board API connector."""

from __future__ import annotations

import re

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

_DEFAULT_BASE_URL = "https://boards-api.greenhouse.io/v1/boards"
_JOB_TYPE_RE = re.compile(
    r"\b(full[\s-]?time|part[\s-]?time|contract|freelance|internship|temporary)\b",
    re.I,
)


def _extract_job_type(item: dict, description: str) -> str:
    for meta in item.get("metadata") or []:
        if not isinstance(meta, dict):
            continue
        name = str(meta.get("name") or "").casefold()
        if any(tok in name for tok in ("employment", "type", "commitment", "time")):
            val = collapse_ws(str(meta.get("value") or ""))
            if val:
                m = _JOB_TYPE_RE.search(val)
                if m:
                    return m.group(1).title()
    match = _JOB_TYPE_RE.search(description[:600])
    return match.group(1).title() if match else ""


def _extract_pay_range(item: dict) -> tuple[str, float | None, float | None, str]:
    for entry in item.get("pay_input_ranges") or []:
        if not isinstance(entry, dict):
            continue
        min_cents = entry.get("min_cents")
        max_cents = entry.get("max_cents")
        currency = str(entry.get("currency_type") or "").strip().upper()
        smin = round(float(min_cents) / 100.0, 2) if isinstance(min_cents, (int, float)) else None
        smax = round(float(max_cents) / 100.0, 2) if isinstance(max_cents, (int, float)) else None
        if smin is None and smax is None:
            continue
        if smin is not None and smax is not None:
            lo = int(smin) if smin.is_integer() else smin
            hi = int(smax) if smax.is_integer() else smax
            text = f"{currency} {lo}-{hi}".strip()
        elif smin is not None:
            lo = int(smin) if smin.is_integer() else smin
            text = f"{currency} {lo}+".strip()
        else:
            hi = int(smax) if smax.is_integer() else smax
            text = f"{currency} up to {hi}".strip()
        return text, smin, smax, currency
    return "", None, None, ""


class GreenhouseConnector(BaseConnector):
    """Fetch public job postings from Greenhouse Job Board API."""

    kind = "greenhouse"

    def _board_token(self) -> str:
        if self.source.identifier:
            return self.source.identifier
        return extract_slug_from_url(
            self.source.url,
            ("boards.greenhouse.io", "job-boards.greenhouse.io", "boards-api.greenhouse.io"),
        )

    def fetch(
        self,
        session: requests.Session,
        timeout: float = 20.0,
        max_bytes: int = 8_000_000,
    ) -> tuple[list[Job], SourceError | None]:
        board = self._board_token()
        if not board:
            return [], SourceError(
                self.source.name, "missing Greenhouse board identifier"
            )

        opts = self.source.options or {}
        base_url = str(opts.get("base_url") or _DEFAULT_BASE_URL).rstrip("/")
        api_url = f"{base_url}/{board}/jobs"
        include_content = "true" if opts.get("include_content", True) else "false"
        pay_transparency = "true" if opts.get("pay_transparency", True) else "false"

        try:
            data = request_json_with_retry(
                session,
                "GET",
                api_url,
                timeout=timeout,
                max_bytes=max_bytes,
                headers={"Accept": "application/json"},
                params={"content": include_content, "pay_transparency": pay_transparency},
                max_retries=int(opts.get("max_retries", 2)),
                rate_limit_delay=float(opts.get("rate_limit_delay", 0.0)),
                sleep_fn=self.sleep_fn,
            )
        except requests.HTTPError as exc:
            status = getattr(exc.response, "status_code", None)
            if status == 404:
                return [], SourceError(
                    self.source.name, f"Greenhouse board {board!r} not found (404)"
                )
            return [], SourceError(self.source.name, f"HTTPError: {exc}")
        except requests.RequestException as exc:
            return [], SourceError(self.source.name, f"{type(exc).__name__}: {exc}")
        except Exception as exc:
            return [], SourceError(self.source.name, f"{type(exc).__name__}: {exc}")

        if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
            return [], SourceError(
                self.source.name, "unexpected Greenhouse API response shape"
            )

        company = self.source.company or humanize_slug(board)
        fstats = FetchStats(raw_count=len(data["jobs"]))
        jobs: list[Job] = []
        for item in data["jobs"]:
            if not isinstance(item, dict):
                fstats.add_skip("invalid_item")
                continue
            title = collapse_ws(str(item.get("title") or ""))
            original_url = str(item.get("absolute_url") or "").strip()
            canonical_url = normalize_url(original_url)
            if not title or not canonical_url:
                fstats.add_skip("missing_title_or_url")
                continue

            loc_obj = item.get("location")
            location = (
                collapse_ws(str(loc_obj.get("name") or ""))
                if isinstance(loc_obj, dict)
                else collapse_ws(str(loc_obj or ""))
            )
            description = clean_html_text(str(item.get("content") or ""), limit=8000)
            posted = parse_date(item.get("first_published") or item.get("updated_at"))
            ext_id = str(item.get("id") or "").strip()
            job_company = collapse_ws(str(item.get("company_name") or "")) or company
            job_type = _extract_job_type(item, description)

            departments = [
                collapse_ws(str(d.get("name") or ""))
                for d in (item.get("departments") or [])
                if isinstance(d, dict) and d.get("name")
            ]
            offices = [
                collapse_ws(str(o.get("location") or o.get("name") or ""))
                for o in (item.get("offices") or [])
                if isinstance(o, dict) and (o.get("location") or o.get("name"))
            ]
            salary_text, salary_min, salary_max, currency = _extract_pay_range(item)

            jobs.append(
                Job(
                    title=title,
                    url=canonical_url,
                    company=job_company,
                    location=location,
                    source=self.source.name,
                    description=description,
                    job_type=job_type,
                    salary=salary_text,
                    salary_min=salary_min,
                    salary_max=salary_max,
                    currency=currency,
                    posted_at=posted,
                    external_id=ext_id or canonical_url,
                    fingerprint=fingerprint(title, job_company, location, canonical_url),
                    raw={
                        "source_type": "greenhouse",
                        "board": board,
                        "original_url": original_url,
                        "application_url": original_url,
                        "external_id": ext_id,
                        "internal_job_id": item.get("internal_job_id"),
                        "requisition_id": item.get("requisition_id"),
                        "departments": departments,
                        "offices": offices,
                        "salary_min": salary_min,
                        "salary_max": salary_max,
                        "currency": currency,
                        "updated_at": item.get("updated_at"),
                    },
                )
            )
        fstats.parsed_count = len(jobs)
        self.last_stats = fstats
        return jobs, None
