"""Base connector interfaces, configuration models and resilient HTTP helpers."""

from __future__ import annotations

import html
import json
import random
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

import requests

from ..models import Job
from ..normalize import strip_html, truncate

_USER_AGENT = "AIJobFinder/1.0 (+https://localhost; QA)"
_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
_DEFAULT_MAX_RETRY_AFTER = 30.0


@dataclass
class SourceError:
    feed: str
    error: str


@dataclass
class SourceConfig:
    """Configuration for any ingestion source (RSS/Atom or direct ATS)."""

    name: str
    kind: str = "rss"
    identifier: str = ""
    url: str = ""
    enabled: bool = True
    company: str = ""
    options: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.kind = (self.kind or "rss").strip().lower()
        self.name = (self.name or self.identifier or self.url or self.kind).strip()
        self.identifier = (self.identifier or "").strip()
        self.url = (self.url or "").strip()
        self.company = (self.company or "").strip()
        if self.options is None:
            self.options = {}


def humanize_slug(slug: str) -> str:
    """Convert a board slug like 'acme-corp' into 'Acme Corp' as a fallback."""
    cleaned = (slug or "").strip().replace("_", " ").replace("-", " ")
    return " ".join(part.capitalize() for part in cleaned.split())


def clean_html_text(value: str, limit: int = 8000) -> str:
    """Decode HTML entities (including double-escaped ATS content) and strip tags."""
    if not value:
        return ""
    unescaped = html.unescape(str(value))
    return truncate(strip_html(unescaped), limit)


def extract_slug_from_url(url: str, expected_hosts: tuple[str, ...]) -> str:
    """Extract the first non-empty path segment if ``url`` matches ``expected_hosts``."""
    if not url:
        return ""
    try:
        parsed = urlparse(url)
    except ValueError:
        return ""
    host = (parsed.netloc or "").lower()
    if not any(host == h or host.endswith("." + h) for h in expected_hosts):
        return ""
    parts = [p for p in (parsed.path or "").split("/") if p]
    return parts[0] if parts else ""


def _retry_after_seconds(headers: Any, default_delay: float, cap: float) -> float:
    raw = None
    if headers is not None:
        raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is not None:
        try:
            seconds = float(str(raw).strip())
            if seconds >= 0:
                return min(seconds, cap)
        except ValueError:
            pass
    return min(default_delay, cap)


def request_bytes_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    *,
    timeout: float = 20.0,
    max_bytes: int = 8_000_000,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    max_retries: int = 2,
    backoff_base: float = 1.0,
    rate_limit_delay: float = 0.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bytes:
    """Execute an HTTP request with bounded size, rate limiting and safe retries.

    Retries timeouts, connection errors, HTTP 429 (honoring numeric
    ``Retry-After``) and transient 5xx responses. Never retries 401/403/404 or
    attempts to bypass access controls.
    """
    req_headers = {"User-Agent": _USER_AGENT}
    if headers:
        req_headers.update(headers)

    if rate_limit_delay > 0:
        sleep_fn(rate_limit_delay)

    last_error: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            with session.request(
                method=method.upper(),
                url=url,
                timeout=timeout,
                headers=req_headers,
                params=params,
                json=json_body,
                stream=True,
            ) as response:
                status = int(getattr(response, "status_code", 200))
                if status in _RETRYABLE_STATUS_CODES:
                    if attempt < max_retries:
                        base_wait = backoff_base * (2**attempt) + random.uniform(0, 0.25)
                        wait = (
                            _retry_after_seconds(
                                getattr(response, "headers", None),
                                base_wait,
                                _DEFAULT_MAX_RETRY_AFTER,
                            )
                            if status == 429
                            else base_wait
                        )
                        sleep_fn(wait)
                        continue
                    response.raise_for_status()

                response.raise_for_status()
                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"response larger than {max_bytes} bytes; skipped")
                    chunks.append(chunk)
                return b"".join(chunks)
        except (requests.Timeout, requests.ConnectionError) as exc:
            last_error = exc
            if attempt < max_retries:
                sleep_fn(backoff_base * (2**attempt))
                continue
            raise
        except requests.HTTPError:
            raise
    if last_error is not None:  # pragma: no cover - defensive
        raise last_error
    raise RuntimeError(f"request failed for {url}")  # pragma: no cover


def request_json_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    **kwargs: Any,
) -> Any:
    """Fetch and decode a JSON response using :func:`request_bytes_with_retry`."""
    raw = request_bytes_with_retry(session, method, url, **kwargs)
    return json.loads(raw.decode("utf-8", errors="replace"))


class BaseConnector(ABC):
    """Abstract base class for job source connectors."""

    kind: str = ""

    def __init__(
        self,
        source: SourceConfig,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.source = source
        self.sleep_fn = sleep_fn

    @abstractmethod
    def fetch(
        self,
        session: requests.Session,
        timeout: float = 20.0,
        max_bytes: int = 8_000_000,
    ) -> tuple[list[Job], SourceError | None]:
        """Fetch and normalize jobs from this source."""
