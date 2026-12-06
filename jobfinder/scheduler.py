"""Timezone-aware APScheduler wiring."""

from __future__ import annotations

import logging
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

log = logging.getLogger("jobfinder.scheduler")


def validate_timezone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"invalid timezone {name!r}: {exc}") from exc


def build_scheduler(settings, pipeline, blocking: bool = True):
    """Create a scheduler with overlap protection and misfire tolerance."""
    tz = validate_timezone(settings.timezone)
    scheduler = (
        BlockingScheduler(timezone=tz) if blocking else BackgroundScheduler(timezone=tz)
    )
    trigger = CronTrigger.from_crontab(settings.schedule_cron, timezone=tz)

    def run_job() -> None:
        log.info("scheduled run starting (tz=%s)", settings.timezone)
        try:
            stats = pipeline.run()
            log.info("scheduled run finished: %s", stats.as_dict())
        except Exception:
            log.exception("scheduled run crashed")

    scheduler.add_job(
        run_job,
        trigger=trigger,
        id="jobfinder-run",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )

    if settings.run_on_start:
        scheduler.add_job(
            run_job,
            trigger=DateTrigger(run_date=datetime.now(tz)),
            id="jobfinder-startup",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=3600,
        )

    return scheduler


def describe_schedule(settings) -> str:
    tz = validate_timezone(settings.timezone)
    trigger = CronTrigger.from_crontab(settings.schedule_cron, timezone=tz)
    now = datetime.now(tz)
    upcoming = trigger.get_next_fire_time(None, now)
    return (
        f"cron={settings.schedule_cron!r} timezone={settings.timezone} "
        f"(now={now.isoformat(timespec='seconds')}, next={upcoming.isoformat(timespec='seconds') if upcoming else 'n/a'})"
    )
