"""Domain models shared across the pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Job:
    title: str
    url: str = ""
    company: str = ""
    location: str = ""
    source: str = ""
    description: str = ""
    job_type: str = ""
    salary: str = ""
    posted_at: str | None = None  # ISO date
    external_id: str = ""
    fingerprint: str = ""
    raw: dict = field(default_factory=dict)
    id: int | None = None
    status: str = "new"
    notion_page_id: str | None = None

    # Unified Freehire-inspired schema fields
    job_id: str = ""
    country: str = ""
    work_mode: str = ""  # remote | hybrid | onsite | unknown
    employment_type: str = ""
    experience_level: str = ""  # intern | entry | mid | senior | lead | unknown
    required_skills: list[str] = field(default_factory=list)
    salary_min: float | None = None
    salary_max: float | None = None
    currency: str = ""
    original_url: str = ""
    application_url: str = ""
    posted_date: str | None = None
    is_active: bool = True
    source_type: str = ""

    def __post_init__(self) -> None:
        raw = self.raw if isinstance(self.raw, dict) else {}
        if not self.url and self.original_url:
            self.url = self.original_url
        if not self.original_url:
            self.original_url = str(raw.get("original_url") or "") or self.url
        if not self.application_url:
            self.application_url = (
                str(raw.get("application_url") or "")
                or self.original_url
                or self.url
            )

        if self.employment_type and not self.job_type:
            self.job_type = self.employment_type
        elif self.job_type and not self.employment_type:
            self.employment_type = self.job_type

        if self.posted_date and not self.posted_at:
            self.posted_at = self.posted_date
        elif self.posted_at and not self.posted_date:
            self.posted_date = self.posted_at

    def display(self) -> str:
        bits = [self.title or "(untitled)"]
        if self.company:
            bits.append(f"@ {self.company}")
        if self.location:
            bits.append(f"[{self.location}]")
        return " ".join(bits)


@dataclass
class AIResult:
    score: int = 0
    eligible: bool = False
    summary: str = ""
    skills_matched: list[str] = field(default_factory=list)
    skills_missing: list[str] = field(default_factory=list)
    job_type: str = ""
    experience: str = ""
    raw: dict = field(default_factory=dict)


@dataclass
class Decision:
    eligible: bool
    reasons: list[str] = field(default_factory=list)

    @property
    def reason_text(self) -> str:
        return "; ".join(self.reasons)


@dataclass
class RunStats:
    fetched: int = 0
    new: int = 0
    duplicates: int = 0
    rejected: int = 0
    scored: int = 0
    synced: int = 0
    sync_failed: int = 0
    ai_unavailable: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "fetched": self.fetched,
            "new": self.new,
            "duplicates": self.duplicates,
            "rejected": self.rejected,
            "scored": self.scored,
            "synced": self.synced,
            "sync_failed": self.sync_failed,
            "ai_unavailable": self.ai_unavailable,
            "errors": list(self.errors),
        }
