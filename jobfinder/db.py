"""SQLite persistence with deduplication and failed-sync recovery."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .models import AIResult, Job
from .normalize import fingerprint, normalize_url

SCHEMA_VERSION = 1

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
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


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
            self.conn.executescript(_SCHEMA)
            self.conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self.conn.commit()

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
    # Jobs
    # ------------------------------------------------------------------
    def add_job(self, job: Job) -> tuple[int, bool]:
        """Insert a job, returning ``(id, is_new)``.

        A job is a duplicate when either its fingerprint (company+title+
        location) or its canonical URL already exists. Duplicates refresh
        ``last_seen`` and fill any previously blank fields.
        """
        fp = job.fingerprint or fingerprint(job.title, job.company, job.location, job.url)
        url = normalize_url(job.url) or f"urn:jobfinder:{fp}"
        now = _iso(utcnow())
        with self._write() as conn:
            row = conn.execute(
                "SELECT id FROM jobs WHERE fingerprint = ? OR url = ? ORDER BY id LIMIT 1",
                (fp, url),
            ).fetchone()
            if row:
                self._refresh_duplicate(conn, int(row["id"]), job, now)
                return int(row["id"]), False
            try:
                cur = conn.execute(
                    """
                    INSERT INTO jobs
                        (fingerprint, url, title, company, location, source,
                         description, job_type, salary, posted_at, external_id,
                         first_seen, last_seen)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    ),
                )
                return int(cur.lastrowid), True
            except sqlite3.IntegrityError:
                row = conn.execute(
                    "SELECT id FROM jobs WHERE fingerprint = ? OR url = ? ORDER BY id LIMIT 1",
                    (fp, url),
                ).fetchone()
                if row is None:
                    raise
                self._refresh_duplicate(conn, int(row["id"]), job, now)
                return int(row["id"]), False

    @staticmethod
    def _refresh_duplicate(conn: sqlite3.Connection, job_id: int, job: Job, now: str) -> None:
        conn.execute(
            """
            UPDATE jobs SET
                last_seen   = ?,
                company     = CASE WHEN COALESCE(company,'')  = '' THEN ? ELSE company  END,
                location    = CASE WHEN COALESCE(location,'') = '' THEN ? ELSE location END,
                description = CASE WHEN COALESCE(description,'') = '' THEN ? ELSE description END,
                job_type    = CASE WHEN COALESCE(job_type,'') = '' THEN ? ELSE job_type END,
                salary      = CASE WHEN COALESCE(salary,'')   = '' THEN ? ELSE salary   END,
                posted_at   = COALESCE(posted_at, ?)
            WHERE id = ?
            """,
            (
                now,
                job.company,
                job.location,
                job.description,
                job.job_type,
                job.salary,
                job.posted_at,
                job_id,
            ),
        )

    def get_job(self, job_id: int) -> Job | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_job(row) if row else None

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> Job:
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
