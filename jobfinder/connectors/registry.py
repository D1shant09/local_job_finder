"""Connector registry and source-configuration loader."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Callable

import requests

from ..models import Job
from .ashby import AshbyConnector
from .base import BaseConnector, FetchStats, SourceConfig, SourceError
from .greenhouse import GreenhouseConnector
from .lever import LeverConnector
from .recruitee import RecruiteeConnector
from .rss import RSSConnector
from .smartrecruiters import SmartRecruitersConnector
from .teamtailor import TeamtailorConnector
from .workable import WorkableConnector
from .workday import WorkdayConnector

CONNECTOR_CLASSES: dict[str, type[BaseConnector]] = {
    "rss": RSSConnector,
    "atom": RSSConnector,
    "greenhouse": GreenhouseConnector,
    "lever": LeverConnector,
    "ashby": AshbyConnector,
    "workday": WorkdayConnector,
    "smartrecruiters": SmartRecruitersConnector,
    "workable": WorkableConnector,
    "recruitee": RecruiteeConnector,
    "teamtailor": TeamtailorConnector,
}


def build_connector(
    source: SourceConfig,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> BaseConnector:
    """Instantiate the matching connector for ``source.kind``."""
    kind = (source.kind or "rss").strip().lower()
    cls = CONNECTOR_CLASSES.get(kind)
    if cls is None:
        supported = ", ".join(sorted(CONNECTOR_CLASSES))
        raise ValueError(
            f"Unsupported source kind {source.kind!r}; expected one of: {supported}"
        )
    return cls(source, sleep_fn=sleep_fn)


def fetch_source_with_stats(
    session: requests.Session,
    source: SourceConfig,
    timeout: float = 20.0,
    max_bytes: int = 8_000_000,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[list[Job], SourceError | None, FetchStats]:
    """Fetch normalized jobs and per-source parse/skip telemetry."""
    try:
        connector = build_connector(source, sleep_fn=sleep_fn)
    except ValueError as exc:
        return [], SourceError(source.name, str(exc)), FetchStats()
    jobs, err = connector.fetch(session, timeout=timeout, max_bytes=max_bytes)
    return jobs, err, connector.last_stats


def fetch_source(
    session: requests.Session,
    source: SourceConfig,
    timeout: float = 20.0,
    max_bytes: int = 8_000_000,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[list[Job], SourceError | None]:
    """Fetch normalized jobs from any configured source."""
    jobs, err, _ = fetch_source_with_stats(
        session, source, timeout=timeout, max_bytes=max_bytes, sleep_fn=sleep_fn
    )
    return jobs, err


def _parse_source_item(item: dict, default_kind: str = "rss") -> SourceConfig | None:
    if not isinstance(item, dict):
        return None
    kind = str(item.get("kind") or item.get("type") or default_kind).strip().lower()
    identifier = str(
        item.get("identifier")
        or item.get("board")
        or item.get("slug")
        or item.get("company_id")
        or ""
    ).strip()
    url = str(item.get("url") or "").strip()
    if kind in {"rss", "atom"} and not url:
        return None
    if kind in {
        "greenhouse",
        "lever",
        "ashby",
        "smartrecruiters",
        "workable",
        "recruitee",
    } and not (identifier or url):
        return None
    if kind in {"workday", "teamtailor"} and not (
        url or identifier or isinstance(item.get("options"), dict)
    ):
        return None

    company = str(item.get("company") or item.get("default_company") or "").strip()
    name = str(item.get("name") or company or identifier or url or kind).strip()
    options = item.get("options")
    if not isinstance(options, dict):
        options = {}

    return SourceConfig(
        name=name,
        kind=kind,
        identifier=identifier,
        url=url,
        enabled=bool(item.get("enabled", True)),
        company=company,
        options=dict(options),
    )


def load_sources(path: str | Path, include_disabled: bool = False) -> list[SourceConfig]:
    """Load RSS feeds and/or direct ATS sources from a JSON config file."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Sources file not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))

    raw_items: list[tuple[dict, str]] = []
    if isinstance(data, dict):
        for entry in data.get("feeds") or []:
            raw_items.append((entry, "rss"))
        for entry in data.get("sources") or []:
            raw_items.append((entry, "rss"))
    elif isinstance(data, list):
        for entry in data:
            raw_items.append((entry, "rss"))

    sources: list[SourceConfig] = []
    for item, default_kind in raw_items:
        parsed = _parse_source_item(item, default_kind=default_kind)
        if parsed is None:
            continue
        if include_disabled or parsed.enabled:
            sources.append(parsed)
    return sources
