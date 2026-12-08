"""RSS/Atom connector adapter wrapping the existing feed parser."""

from __future__ import annotations

import requests

from ..models import Job
from .base import BaseConnector, SourceConfig, SourceError, request_bytes_with_retry


class RSSConnector(BaseConnector):
    """Fetch and parse RSS/Atom job feeds."""

    kind = "rss"

    def fetch(
        self,
        session: requests.Session,
        timeout: float = 20.0,
        max_bytes: int = 8_000_000,
    ) -> tuple[list[Job], SourceError | None]:
        from ..sources import Feed, parse_feed_with_stats

        if not self.source.url:
            return [], SourceError(self.source.name, "missing RSS/Atom feed URL")

        feed = Feed(
            name=self.source.name,
            url=self.source.url,
            enabled=self.source.enabled,
            default_company=self.source.company,
        )
        opts = self.source.options or {}
        try:
            raw = request_bytes_with_retry(
                session,
                "GET",
                feed.url,
                timeout=timeout,
                max_bytes=max_bytes,
                headers={
                    "Accept": "application/rss+xml, application/xml, text/xml, */*"
                },
                max_retries=int(opts.get("max_retries", 2)),
                rate_limit_delay=float(opts.get("rate_limit_delay", 0.0)),
                sleep_fn=self.sleep_fn,
            )
            jobs, err, fstats = parse_feed_with_stats(raw, feed)
            self.last_stats = fstats
            for job in jobs:
                job.raw.setdefault("source_type", "rss")
                job.raw.setdefault("original_url", job.raw.get("link") or job.url)
            return jobs, err
        except requests.RequestException as exc:
            return [], SourceError(self.source.name, f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # defensive: one bad feed must not stop the run
            return [], SourceError(self.source.name, f"{type(exc).__name__}: {exc}")
