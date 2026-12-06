"""SQLite persistence with multi-tier deduplication, migrations and recovery."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .models import AIResult, Job
from .normalize import (
    content_hash,
    fingerprint,
    normalize_job,
    normalize_url,
    text_similarity,
)

SCHEMA_VERSION = 3

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint        TEXT    NOT NULL,
    url                TEXT    NOT NULL,
    title              TEXT    NOT NULL,
    company            TEXT    NOT NULL DEFAULT '',
    location           TEXT    NOT NULL DEFAULT '',
    source             TEXT    NOT NULL DEFAULT '',
    description        TEXT    NOT NULL DEFAULT '',
    job_type           TEXT    NOT NULL DEFAULT '',
    salary             TEXT    NOT NULL DEFAULT '',
    posted_at          TEXT,
    external_id        TEXT    NOT NULL DEFAULT '',
    first_seen         TEXT    NOT NULL,
    last_seen          TEXT    NOT NULL,
    status             TEXT    NOT NULL DEFAULT 'new',
    reject_reason      TEXT,
    ai_score           INTEGER,
    ai_eligible        INTEGER,
    ai_summary         TEXT,
    ai_skills_matched  TEXT,
    ai_skills_missing  TEXT,
    ai_experience      TEXT,
    notion_page_id     TEXT,
    sync_attempts      INTEGER NOT NULL DEFAULT 0,
    next_retry_at      TEXT,
    last_error         TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_fingerprint ON jobs(fingerprint);
CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_url ON jobs(url);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_retry ON jobs(status, next_retry_at);

CREATE TABLE IF NOT EXISTS runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at     TEXT NOT NULL,
    finished_at    TEXT,
    status         TEXT NOT NULL DEFAULT 'running',
    fetched        INTEGER NOT NULL DEFAULT 0,
    new            INTEGER NOT NULL DEFAULT 0,
    duplicates     INTEGER NOT NULL DEFAULT 0,
    rejected       INTEGER NOT NULL DEFAULT 0,
    scored         INTEGER NOT NULL DEFAULT 0,
    synced         INTEGER NOT NULL DEFAULT 0,
    sync_failed    INTEGER NOT NULL DEFAULT 0,
    ai_unavailable INTEGER NOT NULL DEFAULT 0,
    error          TEXT
);

CREATE TABLE IF NOT EXISTS profile_cache (
    cache_key  TEXT PRIMARY KEY,
    payload    TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS duplicate_candidates (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    candidate_job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    similarity       REAL    NOT NULL,
    reason           TEXT    NOT NULL DEFAULT '',
    created_at       TEXT    NOT NULL,
    UNIQUE(job_id, candidate_job_id)
);

CREATE TABLE IF NOT EXISTS job_embeddings (
    job_id       INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    model        TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    vector_json  TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
"""

_FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS jobs_fts USING fts5(
    title,
    company,
    location,
    country,
    required_skills,
    description,
    content='jobs',
    content_rowid='id',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS jobs_ai AFTER INSERT ON jobs BEGIN
    INSERT INTO jobs_fts(rowid, title, company, location, country, required_skills, description)
    VALUES (new.id, new.title, new.company, new.location, new.country, new.required_skills, new.description);
END;

CREATE TRIGGER IF NOT EXISTS jobs_ad AFTER DELETE ON jobs BEGIN
    INSERT INTO jobs_fts(jobs_fts, rowid, title, company, location, country, required_skills, description)
    VALUES ('delete', old.id, old.title, old.company, old.location, old.country, old.required_skills, old.description);
END;

CREATE TRIGGER IF NOT EXISTS jobs_au AFTER UPDATE ON jobs BEGIN
    INSERT INTO jobs_fts(jobs_fts, rowid, title, company, location, country, required_skills, description)
    VALUES ('delete', old.id, old.title, old.company, old.location, old.country, old.required_skills, old.description);
    INSERT INTO jobs_fts(rowid, title, company, location, country, required_skills, description)
    VALUES (new.id, new.title, new.company, new.location, new.country, new.required_skills, new.description);
END;
"""

_V2_COLUMNS: tuple[tuple[str, str], ...] = (
    ("job_id", "TEXT NOT NULL DEFAULT ''"),
    ("source_type", "TEXT NOT NULL DEFAULT ''"),
    ("original_url", "TEXT NOT NULL DEFAULT ''"),
    ("application_url", "TEXT NOT NULL DEFAULT ''"),
    ("country", "TEXT NOT NULL DEFAULT ''"),
    ("work_mode", "TEXT NOT NULL DEFAULT ''"),
    ("employment_type", "TEXT NOT NULL DEFAULT ''"),
    ("experience_level", "TEXT NOT NULL DEFAULT ''"),
    ("required_skills", "TEXT NOT NULL DEFAULT '[]'"),
    ("salary_min", "REAL"),
    ("salary_max", "REAL"),
    ("currency", "TEXT NOT NULL DEFAULT ''"),
    ("posted_date", "TEXT"),
    ("is_active", "INTEGER NOT NULL DEFAULT 1"),
    ("description_hash", "TEXT NOT NULL DEFAULT ''"),
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _is_real_external_id(
    external_id: str, url: str = "", original_url: str = ""
) -> bool:
    ext = (external_id or "").strip()
    if not ext:
        return False
    if ext.startswith(("http://", "https://", "urn:")):
        return False
    if ext in {url, original_url}:
        return False
    return True


def _disambiguated_fingerprint(
    base_fp: str, job: Job, is_real_ext: bool
) -> str:
    suffix = (
        f"ext:{job.source_type}:{job.external_id}"
        if is_real_ext
        else f"desc:{content_hash(job.description)[:16]}"
    )
    return hashlib.sha256(f"{base_fp}|{suffix}".encode("utf-8")).hexdigest()


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.migrate()

    def migrate(self) -> None:
        with self._lock:
            current_ver = int(
                self.conn.execute("PRAGMA user_version").fetchone()[0]
            )
            self.conn.executescript(_SCHEMA)
            self._migrate_v1_to_v2()
            self._migrate_v2_to_v3(current_ver)
            self.conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self.conn.commit()

    def _migrate_v1_to_v2(self) -> None:
        existing_cols = {
            str(row["name"])
            for row in self.conn.execute("PRAGMA table_info(jobs)").fetchall()
        }
        for col_name, col_def in _V2_COLUMNS:
            if col_name not in existing_cols:
                self.conn.execute(
                    f"ALTER TABLE jobs ADD COLUMN {col_name} {col_def}"
                )

        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_job_id ON jobs(job_id)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_ext_id ON jobs(source_type, external_id)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_active_country_mode "
            "ON jobs(is_active, country, work_mode)"
        )

    def _migrate_v2_to_v3(self, current_ver: int) -> None:
        fts_exists = (
            self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs_fts'"
            ).fetchone()
            is not None
        )
        self.conn.executescript(_FTS_SCHEMA)
        if not fts_exists or current_ver < 3:
            self.conn.execute("INSERT INTO jobs_fts(jobs_fts) VALUES('rebuild')")

        # Backfill existing v1 rows cleanly without altering their URL or fingerprint.
        rows = self.conn.execute(
            "SELECT * FROM jobs WHERE COALESCE(job_id, '') = '' OR COALESCE(original_url, '') = ''"
        ).fetchall()
        for row in rows:
            job = self._row_to_job(row)
            normalize_job(job)
            self.conn.execute(
                """
                UPDATE jobs SET
                    job_id           = ?,
                    original_url     = ?,
                    application_url  = ?,
                    country          = ?,
                    work_mode        = ?,
                    employment_type  = ?,
                    experience_level = ?,
                    required_skills  = ?,
                    salary_min       = ?,
                    salary_max       = ?,
                    currency         = ?,
                    posted_date      = ?,
                    description_hash = ?
                WHERE id = ?
                """,
                (
                    job.job_id,
                    job.original_url,
                    job.application_url,
                    job.country,
                    job.work_mode,
                    job.employment_type,
                    job.experience_level,
                    json.dumps(job.required_skills),
                    job.salary_min,
                    job.salary_max,
                    job.currency,
                    job.posted_date,
                    content_hash(job.description),
                    int(row["id"]),
                ),
            )

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def _write(self):
        with self._lock:
            try:
                yield self.conn
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

    # ------------------------------------------------------------------
    # Jobs & Multi-Tier Deduplication
    # ------------------------------------------------------------------
    def _find_duplicate_row(
        self, conn: sqlite3.Connection, job: Job, url: str, fp: str, is_real_ext: bool
    ) -> tuple[sqlite3.Row | None, bool]:
        """Return ``(matching_row, should_disambiguate_fingerprint)``."""
        # Tier 1: Canonical URL match
        row = conn.execute(
            "SELECT * FROM jobs WHERE url = ? ORDER BY id LIMIT 1", (url,)
        ).fetchone()
        if row is not None:
            return row, False

        # Tier 2: External ATS job ID match (scoped by source/company to avoid ID collisions)
        if is_real_ext:
            if job.source_type and job.company:
                row = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE external_id = ? AND source_type = ? AND LOWER(company) = LOWER(?)
                    ORDER BY id LIMIT 1
                    """,
                    (job.external_id, job.source_type, job.company),
                ).fetchone()
            elif job.source_type:
                row = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE external_id = ? AND source_type = ?
                    ORDER BY id LIMIT 1
                    """,
                    (job.external_id, job.source_type),
                ).fetchone()
            elif job.source:
                row = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE external_id = ? AND source = ?
                    ORDER BY id LIMIT 1
                    """,
                    (job.external_id, job.source),
                ).fetchone()
            if row is not None:
                return row, False

        # Tier 3: Normalized fingerprint match with distinct-vacancy guards
        fp_rows = conn.execute(
            "SELECT * FROM jobs WHERE fingerprint = ? ORDER BY id", (fp,)
        ).fetchall()
        if not fp_rows:
            return None, False

        for cand in fp_rows:
            cand_ext_real = _is_real_external_id(
                cand["external_id"], cand["url"], cand["original_url"]
            )
            # Guard A: Distinct external ATS IDs on the same title+company+location are separate vacancies.
            if is_real_ext and cand_ext_real and cand["external_id"] != job.external_id:
                continue
            # Guard B: Substantial descriptions that clearly describe different roles must not merge.
            cand_desc = cand["description"] or ""
            if (
                len(cand_desc) >= 120
                and len(job.description or "") >= 120
                and text_similarity(cand_desc, job.description) < 0.45
            ):
                continue
            return cand, False

        # Fingerprint collided with distinct vacancies -> disambiguate before inserting.
        return None, True

    def _record_duplicate_candidates(
        self, conn: sqlite3.Connection, new_id: int, job: Job, now: str
    ) -> None:
        """Tier 4: Flag high-similarity candidates at the same company."""
        if not job.company:
            return
        rows = conn.execute(
            """
            SELECT id, title, description, external_id, source_type, url, original_url
            FROM jobs
            WHERE LOWER(company) = LOWER(?) AND id != ? AND is_active = 1
            ORDER BY id DESC LIMIT 50
            """,
            (job.company, new_id),
        ).fetchall()
        new_ext_real = _is_real_external_id(
            job.external_id, job.url, job.original_url
        )
        for row in rows:
            cand_ext_real = _is_real_external_id(
                row["external_id"], row["url"], row["original_url"]
            )
            if (
                new_ext_real
                and cand_ext_real
                and job.source_type
                and row["source_type"] == job.source_type
                and job.external_id != row["external_id"]
            ):
                continue
            title_sim = text_similarity(job.title, row["title"])
            if title_sim < 0.70:
                continue
            cand_desc = row["description"] or ""
            if len(job.description or "") >= 40 and len(cand_desc) >= 40:
                desc_sim = text_similarity(job.description, cand_desc)
                similarity = 0.4 * title_sim + 0.6 * desc_sim
            else:
                similarity = title_sim
            if similarity >= 0.80:
                reason = (
                    f"same company ({job.company}), "
                    f"title_sim={title_sim:.2f}, overall={similarity:.2f}"
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO duplicate_candidates
                        (job_id, candidate_job_id, similarity, reason, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (new_id, int(row["id"]), round(similarity, 4), reason, now),
                )

    def add_job(self, job: Job) -> tuple[int, bool]:
        """Insert a job, returning ``(id, is_new)``.

        Deduplicates using canonical URL, external ATS ID, and guarded
        normalized fingerprint matching, plus similarity candidate detection.
        """
        normalize_job(job)
        fp = job.fingerprint or fingerprint(job.title, job.company, job.location, job.url)
        url = normalize_url(job.url) or f"urn:jobfinder:{fp}"
        job.url = url
        is_real_ext = _is_real_external_id(
            job.external_id, url, job.original_url
        )
        desc_hash = content_hash(job.description)
        now = _iso(utcnow())

        with self._write() as conn:
            match, disambiguate = self._find_duplicate_row(
                conn, job, url, fp, is_real_ext
            )
            if match is not None:
                self._refresh_duplicate(conn, int(match["id"]), job, now, desc_hash)
                return int(match["id"]), False

            if disambiguate:
                fp = _disambiguated_fingerprint(fp, job, is_real_ext)
                job.fingerprint = fp
                # Re-check in case this exact disambiguated vacancy already exists.
                again = conn.execute(
                    "SELECT * FROM jobs WHERE fingerprint = ? LIMIT 1", (fp,)
                ).fetchone()
                if again is not None:
                    self._refresh_duplicate(
                        conn, int(again["id"]), job, now, desc_hash
                    )
                    return int(again["id"]), False

            try:
                cur = conn.execute(
                    """
                    INSERT INTO jobs
                        (fingerprint, url, title, company, location, source,
                         description, job_type, salary, posted_at, external_id,
                         first_seen, last_seen, job_id, source_type, original_url,
                         application_url, country, work_mode, employment_type,
                         experience_level, required_skills, salary_min, salary_max,
                         currency, posted_date, is_active, description_hash)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        fp,
                        url,
                        job.title,
                        job.company,
                        job.location,
                        job.source,
                        job.description,
                        job.job_type,
                        job.salary,
                        job.posted_at,
                        job.external_id,
                        now,
                        now,
                        job.job_id,
                        job.source_type,
                        job.original_url,
                        job.application_url,
                        job.country,
                        job.work_mode,
                        job.employment_type,
                        job.experience_level,
                        json.dumps(job.required_skills),
                        job.salary_min,
                        job.salary_max,
                        job.currency,
                        job.posted_date,
                        1 if job.is_active else 0,
                        desc_hash,
                    ),
                )
                new_id = int(cur.lastrowid)
                self._record_duplicate_candidates(conn, new_id, job, now)
                return new_id, True
            except sqlite3.IntegrityError:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE fingerprint = ? OR url = ? ORDER BY id LIMIT 1",
                    (fp, url),
                ).fetchone()
                if row is None:
                    raise
                self._refresh_duplicate(conn, int(row["id"]), job, now, desc_hash)
                return int(row["id"]), False

    @staticmethod
    def _refresh_duplicate(
        conn: sqlite3.Connection,
        job_id: int,
        job: Job,
        now: str,
        desc_hash: str = "",
    ) -> None:
        skills_json = json.dumps(job.required_skills) if job.required_skills else "[]"
        conn.execute(
            """
            UPDATE jobs SET
                last_seen        = ?,
                is_active        = CASE
                    WHEN source_type IN ('greenhouse', 'lever', 'ashby', 'workday')
                         AND ? IN ('', 'rss', 'atom')
                    THEN is_active
                    ELSE 1
                END,
                company          = CASE WHEN COALESCE(company,'')  = '' THEN ? ELSE company  END,
                location         = CASE WHEN COALESCE(location,'') = '' THEN ? ELSE location END,
                description      = CASE WHEN COALESCE(description,'') = '' THEN ? ELSE description END,
                job_type         = CASE WHEN COALESCE(job_type,'') = '' THEN ? ELSE job_type END,
                salary           = CASE WHEN COALESCE(salary,'')   = '' THEN ? ELSE salary   END,
                posted_at        = COALESCE(posted_at, ?),
                posted_date      = COALESCE(posted_date, ?),
                source_type      = CASE WHEN COALESCE(source_type,'') = '' THEN ? ELSE source_type END,
                original_url     = CASE WHEN COALESCE(original_url,'') = '' THEN ? ELSE original_url END,
                application_url  = CASE WHEN COALESCE(application_url,'') = '' THEN ? ELSE application_url END,
                country          = CASE WHEN COALESCE(country,'') = '' THEN ? ELSE country END,
                work_mode        = CASE WHEN COALESCE(work_mode,'') IN ('', 'unknown') THEN ? ELSE work_mode END,
                employment_type  = CASE WHEN COALESCE(employment_type,'') = '' THEN ? ELSE employment_type END,
                experience_level = CASE WHEN COALESCE(experience_level,'') IN ('', 'unknown') THEN ? ELSE experience_level END,
                required_skills  = CASE WHEN COALESCE(required_skills,'[]') IN ('', '[]') THEN ? ELSE required_skills END,
                salary_min       = COALESCE(salary_min, ?),
                salary_max       = COALESCE(salary_max, ?),
                currency         = CASE WHEN COALESCE(currency,'') = '' THEN ? ELSE currency END,
                description_hash = CASE WHEN COALESCE(description_hash,'') = '' THEN ? ELSE description_hash END
            WHERE id = ?
            """,
            (
                now,
                job.source_type,
                job.company,
                job.location,
                job.description,
                job.job_type,
                job.salary,
                job.posted_at,
                job.posted_date,
                job.source_type,
                job.original_url,
                job.application_url,
                job.country,
                job.work_mode,
                job.employment_type,
                job.experience_level,
                skills_json,
                job.salary_min,
                job.salary_max,
                job.currency,
                desc_hash or content_hash(job.description),
                job_id,
            ),
        )

    def get_duplicate_candidates(
        self, job_id: int | None = None, limit: int = 50
    ) -> list[sqlite3.Row]:
        with self._lock:
            if job_id is not None:
                return self.conn.execute(
                    """
                    SELECT * FROM duplicate_candidates
                    WHERE job_id = ? OR candidate_job_id = ?
                    ORDER BY similarity DESC LIMIT ?
                    """,
                    (job_id, job_id, limit),
                ).fetchall()
            return self.conn.execute(
                "SELECT * FROM duplicate_candidates ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()

    def mark_inactive_missing(
        self, source: str, active_urls: set[str]
    ) -> int:
        """Mark previously active jobs from ``source`` inactive if absent."""
        with self._write() as conn:
            rows = conn.execute(
                "SELECT id, url FROM jobs WHERE source = ? AND is_active = 1",
                (source,),
            ).fetchall()
            to_deactivate = [
                int(r["id"]) for r in rows if r["url"] not in active_urls
            ]
            if not to_deactivate:
                return 0
            placeholders = ",".join("?" for _ in to_deactivate)
            conn.execute(
                f"UPDATE jobs SET is_active = 0 WHERE id IN ({placeholders})",
                to_deactivate,
            )
            return len(to_deactivate)

    def get_job(self, job_id: int) -> Job | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_job(row) if row else None

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> Job:
        keys = set(row.keys())
        raw_skills = row["required_skills"] if "required_skills" in keys else "[]"
        try:
            skills = json.loads(raw_skills or "[]")
            if not isinstance(skills, list):
                skills = []
        except json.JSONDecodeError:
            skills = []

        return Job(
            id=int(row["id"]),
            title=row["title"],
            url=row["url"],
            company=row["company"],
            location=row["location"],
            source=row["source"],
            description=row["description"],
            job_type=row["job_type"],
            salary=row["salary"],
            posted_at=row["posted_at"],
            external_id=row["external_id"],
            fingerprint=row["fingerprint"],
            status=row["status"],
            notion_page_id=row["notion_page_id"],
            job_id=row["job_id"] if "job_id" in keys else "",
            source_type=row["source_type"] if "source_type" in keys else "",
            original_url=(row["original_url"] if "original_url" in keys else "") or row["url"],
            application_url=(row["application_url"] if "application_url" in keys else "") or row["url"],
            country=row["country"] if "country" in keys else "",
            work_mode=row["work_mode"] if "work_mode" in keys else "",
            employment_type=(row["employment_type"] if "employment_type" in keys else "") or row["job_type"],
            experience_level=row["experience_level"] if "experience_level" in keys else "",
            required_skills=skills,
            salary_min=row["salary_min"] if "salary_min" in keys else None,
            salary_max=row["salary_max"] if "salary_max" in keys else None,
            currency=row["currency"] if "currency" in keys else "",
            posted_date=(row["posted_date"] if "posted_date" in keys else None) or row["posted_at"],
            is_active=bool(row["is_active"]) if "is_active" in keys else True,
        )

    def get_ai_result(self, job_id: int) -> AIResult | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT ai_score, ai_eligible, ai_summary, ai_skills_matched, "
                "ai_skills_missing, ai_experience FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
        if not row or row["ai_score"] is None:
            return None
        return AIResult(
            score=int(row["ai_score"]),
            eligible=bool(row["ai_eligible"]),
            summary=row["ai_summary"] or "",
            skills_matched=json.loads(row["ai_skills_matched"] or "[]"),
            skills_missing=json.loads(row["ai_skills_missing"] or "[]"),
            experience=row["ai_experience"] or "",
        )

    def set_evaluation(self, job_id: int, result: AIResult, status: str = "scored") -> None:
        with self._write() as conn:
            conn.execute(
                """
                UPDATE jobs SET status = ?, ai_score = ?, ai_eligible = ?,
                    ai_summary = ?, ai_skills_matched = ?, ai_skills_missing = ?,
                    ai_experience = ?, last_error = NULL
                WHERE id = ?
                """,
                (
                    status,
                    int(result.score),
                    1 if result.eligible else 0,
                    result.summary,
                    json.dumps(result.skills_matched),
                    json.dumps(result.skills_missing),
                    result.experience,
                    job_id,
                ),
            )

    def mark_rejected(self, job_id: int, reason: str, status: str = "rejected") -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE jobs SET status = ?, reject_reason = ? WHERE id = ?",
                (status, reason[:2000], job_id),
            )

    def set_status(self, job_id: int, status: str, error: str | None = None) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE jobs SET status = ?, last_error = ? WHERE id = ?",
                (status, (error or "")[:2000] or None, job_id),
            )

    def mark_synced(self, job_id: int, page_id: str) -> None:
        with self._write() as conn:
            conn.execute(
                """
                UPDATE jobs SET status = 'synced', notion_page_id = ?,
                    next_retry_at = NULL, last_error = NULL
                WHERE id = ?
                """,
                (page_id, job_id),
            )

    def mark_sync_failed(
        self, job_id: int, error: str, max_attempts: int = 6
    ) -> bool:
        """Record a sync failure and schedule an exponential-backoff retry.

        Returns ``True`` if the job will be retried, ``False`` once the
        attempt budget is exhausted (job is parked as ``sync_failed``).
        """
        now = utcnow()
        with self._write() as conn:
            row = conn.execute(
                "SELECT sync_attempts FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            attempts = int(row["sync_attempts"]) + 1 if row else 1
            will_retry = attempts < max_attempts
            delay = min(60 * (2 ** max(0, attempts - 1)), 6 * 3600)
            next_retry = _iso(now + timedelta(seconds=delay)) if will_retry else None
            conn.execute(
                """
                UPDATE jobs SET status = 'sync_failed', sync_attempts = ?,
                    next_retry_at = ?, last_error = ?
                WHERE id = ?
                """,
                (attempts, next_retry, error[:2000], job_id),
            )
        return will_retry

    def pending_sync(self, limit: int = 50, max_attempts: int = 6) -> list[Job]:
        now = _iso(utcnow())
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT * FROM jobs
                WHERE status IN ('scored', 'sync_failed')
                  AND notion_page_id IS NULL
                  AND sync_attempts < ?
                  AND (next_retry_at IS NULL OR next_retry_at <= ?)
                ORDER BY id
                LIMIT ?
                """,
                (max_attempts, now, limit),
            ).fetchall()
        return [self._row_to_job(r) for r in rows]

    def pending_scoring(self, limit: int = 50) -> list[Job]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM jobs WHERE status IN ('new', 'ai_failed') ORDER BY id LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._row_to_job(r) for r in rows]

    def list_jobs(self, status: str | None = None, limit: int = 50) -> list[sqlite3.Row]:
        with self._lock:
            if status:
                return self.conn.execute(
                    "SELECT * FROM jobs WHERE status = ? ORDER BY id DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            return self.conn.execute(
                "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()

    def counts(self) -> dict[str, int]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT status, COUNT(*) AS n FROM jobs GROUP BY status"
            ).fetchall()
        return {r["status"]: int(r["n"]) for r in rows}

    # ------------------------------------------------------------------
    # Runs
    # ------------------------------------------------------------------
    def start_run(self) -> int:
        with self._write() as conn:
            cur = conn.execute(
                "INSERT INTO runs (started_at, status) VALUES (?, 'running')",
                (_iso(utcnow()),),
            )
            return int(cur.lastrowid)

    def finish_run(self, run_id: int, stats: dict, status: str = "ok") -> None:
        errors = stats.get("errors") or []
        with self._write() as conn:
            conn.execute(
                """
                UPDATE runs SET finished_at = ?, status = ?, fetched = ?, new = ?,
                    duplicates = ?, rejected = ?, scored = ?, synced = ?,
                    sync_failed = ?, ai_unavailable = ?, error = ?
                WHERE id = ?
                """,
                (
                    _iso(utcnow()),
                    status,
                    stats.get("fetched", 0),
                    stats.get("new", 0),
                    stats.get("duplicates", 0),
                    stats.get("rejected", 0),
                    stats.get("scored", 0),
                    stats.get("synced", 0),
                    stats.get("sync_failed", 0),
                    stats.get("ai_unavailable", 0),
                    "\n".join(errors)[:4000] or None,
                    run_id,
                ),
            )

    def last_runs(self, limit: int = 10) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()

    # ------------------------------------------------------------------
    # Derived candidate profile cache
    # ------------------------------------------------------------------
    def get_profile_cache(self, cache_key: str) -> dict | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT payload FROM profile_cache WHERE cache_key = ?", (cache_key,)
            ).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["payload"])
        except json.JSONDecodeError:
            return None

    def set_profile_cache(self, cache_key: str, payload: dict) -> None:
        with self._write() as conn:
            conn.execute(
                """
                INSERT INTO profile_cache (cache_key, payload, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    payload = excluded.payload,
                    created_at = excluded.created_at
                """,
                (cache_key, json.dumps(payload), _iso(utcnow())),
            )

    # ------------------------------------------------------------------
    # Full-Text Search (FTS5), structured query & embeddings
    # ------------------------------------------------------------------
    def rebuild_fts(self) -> None:
        with self._write() as conn:
            conn.execute("INSERT INTO jobs_fts(jobs_fts) VALUES('rebuild')")

    @staticmethod
    def _build_fts_match(terms: list[str] | str) -> str:
        raw_list = [terms] if isinstance(terms, str) else list(terms)
        tokens: list[str] = []
        seen: set[str] = set()
        for raw in raw_list:
            for part in re.findall(r"[a-zA-Z0-9]+", str(raw)):
                low = part.lower()
                if len(low) >= 2 and low not in seen:
                    seen.add(low)
                    tokens.append(f'"{low}"')
        return " OR ".join(tokens)

    def fts_search(self, terms: list[str] | str, limit: int = 200) -> dict[int, float]:
        """Return ``{job_id: normalized_bm25_score}`` using SQLite FTS5."""
        match_expr = self._build_fts_match(terms)
        if not match_expr:
            return {}
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT rowid AS id, bm25(jobs_fts, 3.0, 1.5, 1.2, 1.2, 2.0, 1.0) AS rank
                FROM jobs_fts
                WHERE jobs_fts MATCH ?
                ORDER BY rank
                LIMIT ?
                """,
                (match_expr, limit),
            ).fetchall()
        out: dict[int, float] = {}
        for row in rows:
            # SQLite FTS5 bm25() returns negative values (more negative = stronger match).
            magnitude = max(0.0, -float(row["rank"]))
            out[int(row["id"])] = magnitude / (magnitude + 1.0) if magnitude > 0 else 0.25
        return out

    def query_jobs(
        self,
        *,
        include_inactive: bool = False,
        work_modes: list[str] | None = None,
        employment_types: list[str] | None = None,
        limit: int = 500,
    ) -> list[Job]:
        """Load jobs applying coarse SQL-level structured filters."""
        clauses: list[str] = []
        params: list[object] = []
        if not include_inactive:
            clauses.append("is_active = 1")
        if work_modes:
            clean_modes = [m.lower() for m in work_modes if m]
            if clean_modes:
                placeholders = ",".join("?" for _ in clean_modes)
                clauses.append(
                    f"(LOWER(work_mode) IN ({placeholders}) OR COALESCE(work_mode, '') IN ('', 'unknown'))"
                )
                params.extend(clean_modes)
        if employment_types:
            clean_types = [t.lower() for t in employment_types if t]
            if clean_types:
                placeholders = ",".join("?" for _ in clean_types)
                clauses.append(
                    f"(LOWER(employment_type) IN ({placeholders}) OR LOWER(job_type) IN ({placeholders}))"
                )
                params.extend(clean_types)
                params.extend(clean_types)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM jobs {where} ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self.conn.execute(sql, params).fetchall()
        return [self._row_to_job(r) for r in rows]

    def upsert_embedding(
        self, job_id: int, model: str, text_hash: str, vector: list[float]
    ) -> None:
        with self._write() as conn:
            conn.execute(
                """
                INSERT INTO job_embeddings (job_id, model, content_hash, vector_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    model        = excluded.model,
                    content_hash = excluded.content_hash,
                    vector_json  = excluded.vector_json,
                    updated_at   = excluded.updated_at
                """,
                (job_id, model, text_hash, json.dumps(vector), _iso(utcnow())),
            )

    def get_embeddings(self, model: str | None = None) -> dict[int, list[float]]:
        with self._lock:
            if model:
                rows = self.conn.execute(
                    "SELECT job_id, vector_json FROM job_embeddings WHERE model = ?",
                    (model,),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT job_id, vector_json FROM job_embeddings"
                ).fetchall()
        out: dict[int, list[float]] = {}
        for row in rows:
            try:
                vec = json.loads(row["vector_json"])
                if isinstance(vec, list) and vec:
                    out[int(row["job_id"])] = [float(x) for x in vec]
            except (ValueError, TypeError):
                continue
        return out

    def jobs_missing_embeddings(self, model: str, limit: int = 100) -> list[Job]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT j.* FROM jobs j
                LEFT JOIN job_embeddings e
                  ON e.job_id = j.id AND e.model = ?
                WHERE j.is_active = 1 AND e.job_id IS NULL
                ORDER BY j.id DESC
                LIMIT ?
                """,
                (model, limit),
            ).fetchall()
        return [self._row_to_job(r) for r in rows]
