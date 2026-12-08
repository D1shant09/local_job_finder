"""Workable Public Widget API connector."""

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

_DEFAULT_BASE_URL = "https://apply.workable.com/api/v1/widget/accounts"


class WorkableConnector(BaseConnector):
    """Fetch public job postings from Workable's widget API."""

    kind = "workable"

    def _account_slug(self) -> str:
        if self.source.identifier:
            return self.source.identifier
        return extract_slug_from_url(self.source.url, ("apply.workable.com",))

    def fetch(
        self,
        session: requests.Session,
        timeout: float = 20.0,
        max_bytes: int = 8_000_000,
    ) -> tuple[list[Job], SourceError | None]:
        slug = self._account_slug()
        if not slug:
            return [], SourceError(
                self.source.name, "missing Workable account identifier"
            )

        opts = self.source.options or {}
        base_url = str(opts.get("base_url") or _DEFAULT_BASE_URL).rstrip("/")
        api_url = f"{base_url}/{slug}"

        try:
            data = request_json_with_retry(
                session,
                "GET",
                api_url,
                timeout=timeout,
                max_bytes=max_bytes,
                headers={"Accept": "application/json"},
                params={"details": "true"},
                max_retries=int(opts.get("max_retries", 2)),
                rate_limit_delay=float(opts.get("rate_limit_delay", 0.0)),
                sleep_fn=self.sleep_fn,
            )
        except requests.HTTPError as exc:
            status = getattr(exc.response, "status_code", None)
            if status == 404:
                return [], SourceError(
                    self.source.name, f"Workable board {slug!r} not found (404)"
                )
            return [], SourceError(self.source.name, f"HTTPError: {exc}")
        except requests.RequestException as exc:
            return [], SourceError(self.source.name, f"{type(exc).__name__}: {exc}")
        except Exception as exc:
            return [], SourceError(self.source.name, f"{type(exc).__name__}: {exc}")

        if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
            return [], SourceError(
                self.source.name, "unexpected Workable API response shape"
            )

        # Workable repeats one posting per location under the same shortcode;
        # group by shortcode to preserve all locations without colliding rows.
        raw_items = data["jobs"]
        fstats = FetchStats(raw_count=len(raw_items))
        grouped: dict[str, list[dict]] = {}
        order: list[str] = []
        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict):
                fstats.add_skip("invalid_item")
                continue
            code = str(item.get("shortcode") or item.get("url") or idx).strip()
            if code not in grouped:
                order.append(code)
                grouped[code] = []
            grouped[code].append(item)

        company = (
            self.source.company
            or collapse_ws(str(data.get("name") or ""))
            or humanize_slug(slug)
        )
        jobs: list[Job] = []
        for code in order:
            rows = grouped[code]
            first = rows[0]
            title = collapse_ws(str(first.get("title") or ""))
            original_url = str(first.get("url") or "").strip()
            canonical_url = normalize_url(original_url)
            if not title or not canonical_url:
                fstats.add_skip("missing_title_or_url", count=len(rows))
                continue

            locs: list[str] = []
            seen_locs: set[str] = set()
            for r in rows:
                loc_str = ", ".join(
                    collapse_ws(str(r.get(k) or ""))
                    for k in ("city", "state", "country")
                    if r.get(k)
                )
                if loc_str and loc_str.casefold() not in seen_locs:
                    seen_locs.add(loc_str.casefold())
                    locs.append(loc_str)
            location = "; ".join(locs)
            is_remote = any(bool(r.get("telecommuting")) for r in rows)
            if is_remote and "remote" not in location.casefold():
                location = f"{location} (Remote)" if location else "Remote"

            description = clean_html_text(str(first.get("description") or ""), limit=8000)
            posted = parse_date(first.get("published_on"))
            job_type = collapse_ws(str(first.get("type") or ""))
            shortcode = str(first.get("shortcode") or "").strip()

            jobs.append(
                Job(
                    title=title,
                    url=canonical_url,
                    company=company,
                    location=location,
                    source=self.source.name,
                    source_type="workable",
                    description=description,
                    job_type=job_type,
                    posted_at=posted,
                    external_id=shortcode or canonical_url,
                    fingerprint=fingerprint(title, company, location, canonical_url),
                    raw={
                        "source_type": "workable",
                        "board": slug,
                        "original_url": original_url,
                        "application_url": f"{canonical_url}/apply" if shortcode else original_url,
                        "external_id": shortcode,
                        "work_mode": "remote" if is_remote else "",
                        "is_remote": is_remote,
                    },
                )
            )
        fstats.parsed_count = len(jobs)
        self.last_stats = fstats
        return jobs, None
