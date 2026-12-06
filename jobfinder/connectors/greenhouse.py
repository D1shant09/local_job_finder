"""Greenhouse Job Board API connector."""

from __future__ import annotations

import re

import requests

from ..models import Job
from ..normalize import collapse_ws, fingerprint, normalize_url, parse_date
from .base import (
    BaseConnector,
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

        try:
            data = request_json_with_retry(
                session,
                "GET",
                api_url,
                timeout=timeout,
                max_bytes=max_bytes,
                headers={"Accept": "application/json"},
                params={"content": include_content},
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
        jobs: list[Job] = []
        for item in data["jobs"]:
            if not isinstance(item, dict):
                continue
            title = collapse_ws(str(item.get("title") or ""))
            original_url = str(item.get("absolute_url") or "").strip()
            canonical_url = normalize_url(original_url)
            if not title or not canonical_url:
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

            jobs.append(
                Job(
                    title=title,
                    url=canonical_url,
                    company=job_company,
                    location=location,
                    source=self.source.name,
                    description=description,
                    job_type=job_type,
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
                        "updated_at": item.get("updated_at"),
                    },
                )
            )
        return jobs, None
