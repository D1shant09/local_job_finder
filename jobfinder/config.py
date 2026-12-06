"""Configuration loading and validation.

All values come from the project ``.env`` file (loaded explicitly by path so it
also works when a script is fed through stdin) with process-environment
overrides taking precedence.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from .resume import ResumeError, discover_resume, load_resume_text

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = PROJECT_ROOT / ".env"
DEFAULT_FEEDS_FILE = PROJECT_ROOT / "config" / "feeds.json"
DEFAULT_SOURCES_FILE = PROJECT_ROOT / "config" / "sources.json"
DEFAULT_DB_PATH = PROJECT_ROOT / "jobfinder.db"

DEFAULT_ALLOWED_LOCATIONS = ["remote", "india"]
DEFAULT_TITLE_BLOCKLIST = [
    "senior",
    "sr.",
    "staff",
    "principal",
    "lead",
    "director",
    "vp",
    "vice president",
    "head of",
    "manager",
    "architect",
    "distinguished",
    "fellow",
]
DEFAULT_USER_SKILLS = ["python", "sql", "javascript", "rest apis", "git", "linux"]
DEFAULT_TARGET_ROLES = [
    "software engineer",
    "backend developer",
    "data analyst",
    "qa engineer",
]


def _load_env() -> None:
    # Passing the path explicitly avoids python-dotenv's ``find_dotenv``
    # AssertionError when running via ``python -`` / stdin.
    if ENV_FILE.exists():
        load_dotenv(dotenv_path=str(ENV_FILE), override=False)


_load_env()


def _get(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip()


def _get_int(name: str, default: int) -> int:
    raw = _get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


def _get_float(name: str, default: float) -> float:
    raw = _get(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


def _get_bool(name: str, default: bool = False) -> bool:
    raw = _get(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "y", "on"}


def _get_list(name: str, default: list[str] | None = None) -> list[str]:
    raw = _get(name)
    if not raw:
        return list(default or [])
    return [part.strip() for part in raw.split(",") if part.strip()]


def _resolve_path(value: str, default: Path) -> Path:
    raw = value or str(default)
    path = Path(raw)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path


@dataclass
class Settings:
    notion_token: str
    notion_database_id: str
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:7b"
    ollama_embed_model: str = ""
    ollama_timeout: float = 180.0
    db_path: Path = DEFAULT_DB_PATH
    timezone: str = "UTC"
    schedule_cron: str = "0 9 * * *"
    run_on_start: bool = False
    feeds_file: Path = DEFAULT_FEEDS_FILE
    sources_file: Path | None = None
    sources_file_explicit: bool = False
    resume_path: Path | None = None
    resume_text: str = ""
    resume_error: str = ""
    max_jobs_per_run: int = 200
    max_age_days: int = 30
    max_years_experience: int = 2
    min_match_score: int = 70
    sync_max_attempts: int = 50
    notion_status: str = "Not started"
    http_timeout: float = 20.0
    max_feed_bytes: int = 8_000_000
    log_level: str = "INFO"
    dry_run: bool = False
    profile_mode: str = "resume"
    allowed_locations: list[str] = field(
        default_factory=lambda: list(DEFAULT_ALLOWED_LOCATIONS)
    )
    strict_location: bool = False
    blocked_companies: list[str] = field(default_factory=list)
    title_blocklist: list[str] = field(
        default_factory=lambda: list(DEFAULT_TITLE_BLOCKLIST)
    )
    user_skills: list[str] = field(default_factory=lambda: list(DEFAULT_USER_SKILLS))
    target_roles: list[str] = field(default_factory=lambda: list(DEFAULT_TARGET_ROLES))

    @classmethod
    def from_env(cls) -> "Settings":
        resume_setting = _get("RESUME_PATH")
        resume_path: Path | None
        if resume_setting:
            resume_path = _resolve_path(resume_setting, PROJECT_ROOT / "resume.txt")
        else:
            resume_path = discover_resume(PROJECT_ROOT)

        resume_text = ""
        resume_error = ""
        if resume_path is not None:
            try:
                resume_text = load_resume_text(resume_path)
            except ResumeError as exc:
                resume_error = str(exc)
            except Exception as exc:  # defensive: never block startup on a bad file
                resume_error = f"{type(exc).__name__}: {exc}"

        sources_setting = _get("SOURCES_FILE")
        sources_file_explicit = bool(sources_setting)
        if sources_setting:
            sources_file: Path | None = _resolve_path(
                sources_setting, DEFAULT_SOURCES_FILE
            )
        elif DEFAULT_SOURCES_FILE.exists():
            sources_file = DEFAULT_SOURCES_FILE
        else:
            sources_file = None

        return cls(
            notion_token=_get("NOTION_TOKEN"),
            notion_database_id=_get("NOTION_DATABASE_ID") or _get("NOTION_DATA_SOURCE_ID"),
            ollama_url=_get("OLLAMA_URL", "http://localhost:11434").rstrip("/"),
            ollama_model=_get("OLLAMA_MODEL", "qwen2.5:7b"),
            ollama_embed_model=_get("OLLAMA_EMBED_MODEL"),
            ollama_timeout=_get_float("OLLAMA_TIMEOUT", 180.0),
            db_path=_resolve_path(_get("DB_PATH"), DEFAULT_DB_PATH),
            timezone=_get("SCHEDULE_TIMEZONE") or _get("TZ") or "UTC",
            schedule_cron=_get("SCHEDULE_CRON", "0 9 * * *"),
            run_on_start=_get_bool("RUN_ON_START", False),
            feeds_file=_resolve_path(_get("FEEDS_FILE"), DEFAULT_FEEDS_FILE),
            sources_file=sources_file,
            sources_file_explicit=sources_file_explicit,
            resume_path=resume_path,
            resume_text=resume_text,
            resume_error=resume_error,
            max_jobs_per_run=_get_int("MAX_JOBS_PER_RUN", 200),
            max_age_days=_get_int("MAX_AGE_DAYS", 30),
            max_years_experience=_get_int("MAX_YEARS_EXPERIENCE", 2),
            min_match_score=_get_int("MIN_MATCH_SCORE", 70),
            sync_max_attempts=_get_int("SYNC_MAX_ATTEMPTS", 50),
            notion_status=_get("NOTION_STATUS", "Not started"),
            http_timeout=_get_float("HTTP_TIMEOUT", 20.0),
            max_feed_bytes=_get_int("MAX_FEED_BYTES", 8_000_000),
            log_level=_get("LOG_LEVEL", "INFO").upper(),
            dry_run=_get_bool("DRY_RUN", False),
            profile_mode=_get("PROFILE_MODE", "resume").lower(),
            allowed_locations=_get_list("ALLOWED_LOCATIONS", DEFAULT_ALLOWED_LOCATIONS),
            strict_location=_get_bool("STRICT_LOCATION", False),
            blocked_companies=_get_list("BLOCKED_COMPANIES"),
            title_blocklist=_get_list("TITLE_BLOCKLIST", DEFAULT_TITLE_BLOCKLIST),
            user_skills=_get_list("USER_SKILLS", DEFAULT_USER_SKILLS),
            target_roles=_get_list("TARGET_ROLES", DEFAULT_TARGET_ROLES),
        )

    # ------------------------------------------------------------------
    def validate(self) -> list[str]:
        errors: list[str] = []
        if not self.notion_token:
            errors.append("NOTION_TOKEN is missing.")
        elif not (self.notion_token.startswith("ntn_") or self.notion_token.startswith("secret_")):
            errors.append("NOTION_TOKEN does not look like a Notion integration token.")
        if not self.notion_database_id:
            errors.append("NOTION_DATABASE_ID is missing.")
        else:
            compact = self.notion_database_id.replace("-", "")
            if len(compact) != 32 or any(c not in "0123456789abcdefABCDEF" for c in compact):
                errors.append("NOTION_DATABASE_ID is not a valid 32-character Notion ID.")
        if not self.ollama_url.startswith(("http://", "https://")):
            errors.append("OLLAMA_URL must start with http:// or https://.")
        if not self.ollama_model:
            errors.append("OLLAMA_MODEL is missing.")
        if not (0 <= self.min_match_score <= 100):
            errors.append("MIN_MATCH_SCORE must be between 0 and 100.")
        if self.max_years_experience < 0:
            errors.append("MAX_YEARS_EXPERIENCE must be >= 0.")
        try:
            from zoneinfo import ZoneInfo

            ZoneInfo(self.timezone)
        except Exception:
            errors.append(f"SCHEDULE_TIMEZONE {self.timezone!r} is not a valid IANA timezone.")
        if not self.feeds_file.exists():
            errors.append(f"Feeds file not found: {self.feeds_file}")
        if self.sources_file_explicit and self.sources_file and not self.sources_file.exists():
            errors.append(f"Sources file not found: {self.sources_file}")
        if self.schedule_cron:
            try:
                from apscheduler.triggers.cron import CronTrigger

                CronTrigger.from_crontab(self.schedule_cron)
            except Exception as exc:
                errors.append(f"SCHEDULE_CRON {self.schedule_cron!r} is invalid: {exc}")
        if self.resume_error:
            errors.append(self.resume_error)
        elif self.resume_path is not None and not self.resume_path.exists():
            errors.append(f"Resume file not found: {self.resume_path}")
        if self.profile_mode not in {"resume", "merge", "env"}:
            errors.append("PROFILE_MODE must be one of: resume, merge, env.")
        return errors

    def profile(
        self,
        skills: list[str] | None = None,
        target_roles: list[str] | None = None,
        years_experience: int | None = None,
    ) -> dict[str, object]:
        return {
            "skills": list(skills) if skills is not None else list(self.user_skills),
            "target_roles": (
                list(target_roles) if target_roles is not None else list(self.target_roles)
            ),
            "allowed_locations": self.allowed_locations,
            "max_years_experience": self.max_years_experience,
            "years_experience": years_experience,
            "resume": self.resume_text,
        }

    def redacted(self) -> dict[str, object]:
        token = self.notion_token
        masked = f"{token[:4]}…{token[-4:]}" if len(token) > 8 else "(unset)"
        return {
            "notion_token": masked,
            "notion_database_id": self.notion_database_id,
            "ollama_url": self.ollama_url,
            "ollama_model": self.ollama_model,
            "ollama_embed_model": self.ollama_embed_model or None,
            "db_path": str(self.db_path),
            "sources_file": str(self.sources_file) if self.sources_file else None,
            "timezone": self.timezone,
            "schedule_cron": self.schedule_cron,
            "min_match_score": self.min_match_score,
            "max_years_experience": self.max_years_experience,
            "allowed_locations": self.allowed_locations,
            "strict_location": self.strict_location,
            "resume_path": str(self.resume_path) if self.resume_path else None,
            "resume_chars": len(self.resume_text),
            "profile_mode": self.profile_mode,
            "dry_run": self.dry_run,
        }
