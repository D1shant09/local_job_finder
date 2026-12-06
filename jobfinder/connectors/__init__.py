"""Modular job-source connectors (RSS/Atom and direct ATS APIs)."""

from .ashby import AshbyConnector
from .base import BaseConnector, SourceConfig, SourceError
from .greenhouse import GreenhouseConnector
from .lever import LeverConnector
from .registry import CONNECTOR_CLASSES, build_connector, fetch_source, load_sources
from .rss import RSSConnector
from .workday import WorkdayConnector

__all__ = [
    "AshbyConnector",
    "BaseConnector",
    "CONNECTOR_CLASSES",
    "GreenhouseConnector",
    "LeverConnector",
    "RSSConnector",
    "SourceConfig",
    "SourceError",
    "WorkdayConnector",
    "build_connector",
    "fetch_source",
    "load_sources",
]
