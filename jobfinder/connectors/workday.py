"""Workday CXS public career endpoint connector."""

from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import PurePosixPath
from urllib.parse import urlparse

import requests

from ..models import Job
from ..normalize import collapse_ws, fingerprint, normalize_url, parse_date, truncate
from .base import (
    BaseConnector,
    FetchStats,
    SourceConfig,
    SourceError,
    clean_html_text,
    humanize_slug,
    request_json_with_retry,
)

_DAYS_AGO_RE = re.compile(r"posted\s+(\d+)\+?\s+days?\s+ago", re.I)


def _safe_external_path(path: str) -> str:
    """Accept only clean relative Workday posting paths (no traversal/scheme/query)."""
    cleaned = (path or "").strip()
    if not cleaned or not cleaned.startswith("/"):
        return ""
    if any(tok in cleaned for tok in ("\\", "@", "://", "?", "#")) or any(
        c.isspace() or ord(c) < 32 for c in cleaned
    ):
        return ""
    if ".." in PurePosixPath(cleaned).parts:
        return ""
    return cleaned


def _parse_workday_posted_on(value: str | None, today: date | None = None) -> str | None:
    if not value:
        return None
    iso = parse_date(value)
    if iso:
        return iso
    today = today or date.today()
    lowered = value.strip().casefold()
    if "today" in lowered:
        return today.isoformat()
    if "yesterday" in lowered:
        return (today - timedelta(days=1)).isoformat()
    # "Posted 30+ Days Ago" is a lower bound, not an exact date.
    if "+" in lowered:
        return None
    match = _DAYS_AGO_RE.search(lowered)
    if match:
        days = int(match.group(1))
        return (today - timedelta(days=days)).isoformat()
    return None


def resolve_workday_target(source: SourceConfig) -> tuple[str, str, str, str] | None:
    """Resolve ``(host, tenant, site, locale)`` from Workday SourceConfig."""
    opts = source.options or {}
    host = str(opts.get("host") or "").strip()
    tenant = str(opts.get("tenant") or "").strip()
    site = str(opts.get("site") or "").strip()
    locale = str(opts.get("locale") or "en-US").strip() or "en-US"

    if host and tenant and site:
        return host, tenant, site, locale

    raw_url = source.url or source.identifier
    if raw_url and "://" not in raw_url and "/" in raw_url and "." in raw_url.split("/")[0]:
        raw_url = "https://" + raw_url

    if raw_url.startswith(("http://", "https://")):
        parsed = urlparse(raw_url)
        host = host or parsed.netloc
        parts = [p for p in parsed.path.split("/") if p]
        # Handle CXS API URL: /wday/cxs/{tenant}/{site}/jobs
        if len(parts) >= 4 and parts[0] == "wday" and parts[1] == "cxs":
            tenant = tenant or parts[2]
            site = site or parts[3]
        elif parts:
            # Handle career site URL: /{locale}/{site} or /{site}
            if re.match(r"^[a-z]{2}(?:-[A-Z]{2})?$", parts[0]) and len(parts) >= 2:
                locale = parts[0]
                site = site or parts[1]
            else:
                site = site or parts[0]
            if not tenant and host:
                tenant = host.split(".")[0]
    elif source.identifier and "/" in source.identifier:
        parts = [p for p in source.identifier.split("/") if p]
        if len(parts) >= 2:
            tenant = tenant or parts[0]
            site = site or parts[1]

    if host and tenant and site:
        return host, tenant, site, locale
    return None


class WorkdayConnector(BaseConnector):
    """Fetch public postings from supported Workday CXS career endpoints."""

    kind = "workday"

    def fetch(
        self,
        session: requests.Session,
        timeout: float = 20.0,
        max_bytes: int = 8_000_000,
    ) -> tuple[list[Job], SourceError | None]:
        target = resolve_workday_target(self.source)
        if target is None:
            return [], SourceError(
                self.source.name,
                "invalid Workday config; provide host/tenant/site options or a myworkdayjobs.com URL",
            )
        host, tenant, site, locale = target
        opts = self.source.options or {}
        page_size = max(1, min(50, int(opts.get("page_size", 20))))
        max_pages = max(1, int(opts.get("max_pages", 5)))
        fetch_details = bool(opts.get("fetch_details", True))
        max_detail_fetches = max(0, int(opts.get("max_detail_fetches", 50)))
        search_text = str(opts.get("search_text") or "")
        applied_facets = opts.get("applied_facets") or {}
        max_retries = int(opts.get("max_retries", 2))
        rate_delay = float(opts.get("rate_limit_delay", 0.0))

        base_cxs = f"https://{host}/wday/cxs/{tenant}/{site}"
        list_url = f"{base_cxs}/jobs"
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": f"https://{host}",
            "Referer": f"https://{host}/{locale}/{site}",
        }

        postings: list[dict] = []
        offset = 0
        for page in range(max_pages):
            payload = {
                "appliedFacets": applied_facets,
                "limit": page_size,
                "offset": offset,
                "searchText": search_text,
            }
            try:
                data = request_json_with_retry(
                    session,
                    "POST",
                    list_url,
                    timeout=timeout,
                    max_bytes=max_bytes,
                    headers=headers,
                    json_body=payload,
                    max_retries=max_retries,
                    rate_limit_delay=rate_delay if page == 0 else max(rate_delay, 0.1 if rate_delay else 0.0),
                    sleep_fn=self.sleep_fn,
                )
            except requests.HTTPError as exc:
                status = getattr(exc.response, "status_code", None)
                return [], SourceError(
                    self.source.name,
                    f"Workday endpoint returned HTTP {status}: {exc}",
                )
            except requests.RequestException as exc:
                return [], SourceError(self.source.name, f"{type(exc).__name__}: {exc}")
            except Exception as exc:
                return [], SourceError(self.source.name, f"{type(exc).__name__}: {exc}")

            if not isinstance(data, dict):
                return [], SourceError(
                    self.source.name, "unexpected Workday API response shape"
                )
            batch = data.get("jobPostings") or []
            if not isinstance(batch, list):
                return [], SourceError(
                    self.source.name, "unexpected Workday jobPostings field"
                )
            postings.extend(p for p in batch if isinstance(p, dict))
            total = int(data.get("total") or 0)
            offset += len(batch)
            if not batch or (total and offset >= total) or len(batch) < page_size:
                break

        company = self.source.company or humanize_slug(tenant)
        fstats = FetchStats(raw_count=len(postings))
        jobs: list[Job] = []
        detail_count = 0

        for item in postings:
            title = collapse_ws(str(item.get("title") or ""))
            ext_path = _safe_external_path(str(item.get("externalPath") or ""))
            default_url = (
                f"https://{host}/{locale}/{site}{ext_path}"
                if ext_path
                else ""
            )
            raw_ext_url = str(item.get("externalUrl") or "").strip()
            original_url = raw_ext_url if normalize_url(raw_ext_url) else default_url

            detail_info: dict = {}
            if fetch_details and ext_path and detail_count < max_detail_fetches:
                detail_count += 1
                detail_url = f"{base_cxs}{ext_path}"
                try:
                    detail_data = request_json_with_retry(
                        session,
                        "GET",
                        detail_url,
                        timeout=timeout,
                        max_bytes=max_bytes,
                        headers={
                            "Accept": "application/json",
                            "Origin": f"https://{host}",
                            "Referer": original_url or f"https://{host}/{locale}/{site}",
                        },
                        max_retries=max_retries,
                        rate_limit_delay=rate_delay,
                        sleep_fn=self.sleep_fn,
                    )
                    if isinstance(detail_data, dict):
                        detail_info = detail_data.get("jobPostingInfo") or {}
                        if not isinstance(detail_info, dict):
                            detail_info = {}
                except Exception:
                    # Detail failure must not drop the listing itself.
                    detail_info = {}

            detail_ext_url = str(detail_info.get("externalUrl") or "").strip()
            if detail_ext_url and normalize_url(detail_ext_url):
                original_url = detail_ext_url
            canonical_url = normalize_url(original_url)
            if not title or not canonical_url:
                fstats.add_skip("missing_title_or_url")
                continue

            location = collapse_ws(
                str(detail_info.get("location") or item.get("locationsText") or "")
            )
            remote_type = collapse_ws(str(detail_info.get("remoteType") or ""))
            if remote_type.lower() == "remote" and "remote" not in location.casefold():
                location = f"{location} (Remote)" if location else "Remote"

            job_type = collapse_ws(
                str(detail_info.get("timeType") or item.get("timeType") or "")
            )
            if not job_type:
                for b in item.get("bulletFields") or []:
                    if any(
                        tok in str(b).casefold()
                        for tok in ("full", "part", "contract", "intern", "temp")
                    ):
                        job_type = collapse_ws(str(b))
                        break

            raw_desc = str(detail_info.get("jobDescription") or "")
            description = (
                clean_html_text(raw_desc, limit=8000)
                if raw_desc
                else truncate(
                    " | ".join(
                        collapse_ws(str(x))
                        for x in ([item.get("postedOn")] + list(item.get("bulletFields") or []))
                        if x
                    ),
                    8000,
                )
            )
            posted = parse_date(detail_info.get("startDate")) or _parse_workday_posted_on(
                str(item.get("postedOn") or detail_info.get("postedOn") or "")
            )
            req_id = str(
                detail_info.get("jobReqId")
                or item.get("requisitionId")
                or (item.get("bulletFields") or [""])[0]
                or ext_path
            ).strip()

            jobs.append(
                Job(
                    title=title,
                    url=canonical_url,
                    company=company,
                    location=location,
                    source=self.source.name,
                    description=description,
                    job_type=job_type,
                    posted_at=posted,
                    external_id=req_id or canonical_url,
                    fingerprint=fingerprint(title, company, location, canonical_url),
                    raw={
                        "source_type": "workday",
                        "host": host,
                        "tenant": tenant,
                        "site": site,
                        "external_path": ext_path,
                        "original_url": original_url,
                        "application_url": original_url,
                        "external_id": req_id,
                        "requisition_id": req_id,
                        "work_mode": remote_type.lower() if remote_type else "",
                    },
                )
            )
        fstats.parsed_count = len(jobs)
        self.last_stats = fstats
        return jobs, None
