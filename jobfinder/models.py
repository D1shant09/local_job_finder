"""Domain models shared across the pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Job:
    title: str
    url: str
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
