"""Modular job-source connectors (RSS/Atom and direct ATS APIs)."""

from .ashby import AshbyConnector
from .base import BaseConnector, FetchStats, SourceConfig, SourceError
from .greenhouse import GreenhouseConnector
from .lever import LeverConnector
from .recruitee import RecruiteeConnector
from .registry import (
    CONNECTOR_CLASSES,
    build_connector,
    fetch_source,
    fetch_source_with_stats,
    load_sources,
)
from .rss import RSSConnector
from .smartrecruiters import SmartRecruitersConnector
from .teamtailor import TeamtailorConnector
from .workable import WorkableConnector
from .workday import WorkdayConnector

__all__ = [
    "AshbyConnector",
    "BaseConnector",
    "CONNECTOR_CLASSES",
    "FetchStats",
    "GreenhouseConnector",
    "LeverConnector",
    "RSSConnector",
    "RecruiteeConnector",
    "SmartRecruitersConnector",
    "SourceConfig",
    "SourceError",
    "TeamtailorConnector",
    "WorkableConnector",
    "WorkdayConnector",
    "build_connector",
    "fetch_source",
    "fetch_source_with_stats",
    "load_sources",
]
