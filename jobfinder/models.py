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
class UpsertResult:
    job_id: int
    outcome: str  # inserted | updated | reopened | exact_duplicate
    is_new: bool
    content_changed: bool = False
    reopened: bool = False
    probable_duplicate_of: int | None = None
    previous_status: str = ""


@dataclass
class SourceStats:
    source: str
    kind: str = "rss"
    fetched: int = 0
    parsed: int = 0
    normalization_failed: int = 0
    new: int = 0
    inserted: int = 0
    updated: int = 0
    exact_duplicates: int = 0
    probable_duplicates: int = 0
    reopened: int = 0
    closed_expired: int = 0
    skipped: int = 0
    skipped_reasons: dict[str, int] = field(default_factory=dict)
    eligible_for_ai: int = 0
    rejected: int = 0
    scored: int = 0
    synced: int = 0
    errors: list[str] = field(default_factory=list)

    def add_skip(self, reason: str, count: int = 1) -> None:
        if count <= 0:
            return
        self.skipped += count
        self.skipped_reasons[reason] = self.skipped_reasons.get(reason, 0) + count

    def as_dict(self) -> dict:
        return {
            "source": self.source,
            "kind": self.kind,
            "fetched": self.fetched,
            "parsed": self.parsed,
            "normalization_failed": self.normalization_failed,
            "new": self.new,
            "inserted": self.inserted,
            "updated": self.updated,
            "exact_duplicates": self.exact_duplicates,
            "probable_duplicates": self.probable_duplicates,
            "reopened": self.reopened,
            "closed_expired": self.closed_expired,
            "skipped": self.skipped,
            "skipped_reasons": dict(self.skipped_reasons),
            "eligible_for_ai": self.eligible_for_ai,
            "rejected": self.rejected,
            "scored": self.scored,
            "synced": self.synced,
            "errors": list(self.errors),
        }


@dataclass
class RunStats:
    fetched: int = 0
    parsed: int = 0
    normalization_failed: int = 0
    new: int = 0
    inserted: int = 0
    updated: int = 0
    duplicates: int = 0
    exact_duplicates: int = 0
    probable_duplicates: int = 0
    reopened: int = 0
    closed_expired: int = 0
    skipped: int = 0
    skipped_reasons: dict[str, int] = field(default_factory=dict)
    eligible_for_ai: int = 0
    rejected: int = 0
    scored: int = 0
    synced: int = 0
    sync_failed: int = 0
    ai_unavailable: int = 0
    errors: list[str] = field(default_factory=list)
    per_source: dict[str, SourceStats] = field(default_factory=dict)

    def source_stats(self, source: str, kind: str = "rss") -> SourceStats:
        key = source or "(unknown)"
        if key not in self.per_source:
            self.per_source[key] = SourceStats(source=key, kind=kind)
        return self.per_source[key]

    def add_skip(self, source: str, reason: str, count: int = 1, kind: str = "rss") -> None:
        if count <= 0:
            return
        self.skipped += count
        self.skipped_reasons[reason] = self.skipped_reasons.get(reason, 0) + count
        self.source_stats(source, kind=kind).add_skip(reason, count)

    def as_dict(self) -> dict:
        return {
            "fetched": self.fetched,
            "parsed": self.parsed,
            "normalization_failed": self.normalization_failed,
            "new": self.new,
            "inserted": self.inserted,
            "updated": self.updated,
            "duplicates": self.duplicates,
            "exact_duplicates": self.exact_duplicates,
            "probable_duplicates": self.probable_duplicates,
            "reopened": self.reopened,
            "closed_expired": self.closed_expired,
            "skipped": self.skipped,
            "skipped_reasons": dict(self.skipped_reasons),
            "eligible_for_ai": self.eligible_for_ai,
            "rejected": self.rejected,
            "scored": self.scored,
            "synced": self.synced,
            "sync_failed": self.sync_failed,
            "ai_unavailable": self.ai_unavailable,
            "errors": list(self.errors),
            "per_source": {k: v.as_dict() for k, v in self.per_source.items()},
        }
