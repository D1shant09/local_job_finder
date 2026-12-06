"""End-to-end pipeline: fetch → dedupe → filter → score → sync."""

from __future__ import annotations

import hashlib
import logging
import math

import requests

from .connectors import SourceConfig, fetch_source
from .db import Database
from .eligibility import evaluate
from .models import AIResult, Job, RunStats
from .normalize import normalize_job, normalize_url
from .notion_sync import NotionSync
from .ollama_client import OllamaClient, OllamaError
from .search.embeddings import index_job_embeddings
from .sources import Feed, SourceError, fetch_feed

log = logging.getLogger("jobfinder.pipeline")


def _unique(items: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = str(item).strip()
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            out.append(text)
    return out


class Pipeline:
    def __init__(
        self,
        settings,
        db: Database,
        feeds: list[Feed],
        ollama: OllamaClient | None = None,
        notion: NotionSync | None = None,
        session: requests.Session | None = None,
        fetcher=None,
    ):
        self.settings = settings
        self.db = db
        self.feeds = feeds
        self.ollama = ollama
        self.notion = notion
        self.session = session or requests.Session()
        self.fetcher = fetcher or self._default_fetch
        self.profile = settings.profile()

    # ------------------------------------------------------------------
    def _refresh_profile(self, stats: RunStats) -> None:
        """Derive skills/target roles from the resume once, then cache by hash."""
        if self.settings.profile_mode == "env":
            self.profile = self.settings.profile()
            return
        resume = self.settings.resume_text.strip()
        if not resume or self.ollama is None:
            self.profile = self.settings.profile()
            return

        cache_key = hashlib.sha256(
            f"{self.settings.profile_mode}\n{resume}".encode("utf-8")
        ).hexdigest()
        derived = self.db.get_profile_cache(cache_key)
        if derived is None:
            try:
                derived = self.ollama.extract_profile(resume)
            except OllamaError as exc:
                stats.errors.append(f"profile extraction: {exc}")
                log.warning("resume profile extraction failed: %s", exc)
                self.profile = self.settings.profile()
                return
            self.db.set_profile_cache(cache_key, derived)
            log.info("derived candidate profile from resume and cached it")

        self.profile = self._compose_profile(derived)
        log.info(
            "profile mode=%s skills=%s roles=%s",
            self.settings.profile_mode,
            ", ".join(map(str, self.profile.get("skills", []))) or "(none)",
            ", ".join(map(str, self.profile.get("target_roles", []))) or "(none)",
        )

    def _compose_profile(self, derived: dict) -> dict:
        base = self.settings.profile()
        derived_skills = [s for s in derived.get("skills", []) if str(s).strip()]
        derived_roles = [s for s in derived.get("target_roles", []) if str(s).strip()]
        if self.settings.profile_mode == "merge":
            skills = _unique(derived_skills + list(base["skills"]))
            roles = _unique(derived_roles + list(base["target_roles"]))
        else:  # resume: prefer what the model read from the resume
            skills = derived_skills or list(base["skills"])
            roles = derived_roles or list(base["target_roles"])

        profile = self.settings.profile(
            skills=skills,
            target_roles=roles,
            years_experience=derived.get("years_experience"),
        )
        profile["seniority"] = derived.get("seniority") or "unknown"
        profile["derived_locations"] = derived.get("locations", [])
        return profile

    # ------------------------------------------------------------------
    def _default_fetch(self, source: Feed | SourceConfig):
        if isinstance(source, SourceConfig):
            return fetch_source(
                self.session,
                source,
                timeout=self.settings.http_timeout,
                max_bytes=self.settings.max_feed_bytes,
            )
        return fetch_feed(
            self.session,
            source,
            timeout=self.settings.http_timeout,
            max_bytes=self.settings.max_feed_bytes,
        )

    def _fetch_all(self, stats: RunStats) -> list[Job]:
        jobs: list[Job] = []
        budget = max(1, int(self.settings.max_jobs_per_run))
        # Share the budget across feeds so feed order cannot starve later feeds.
        per_feed = max(1, math.ceil(budget / max(1, len(self.feeds))))
        fetched_total = 0
        for feed in self.feeds:
            found, error = self.fetcher(feed)
            if error:
                message = error.error if isinstance(error, SourceError) else str(error)
                stats.errors.append(f"feed {feed.name}: {message}")
                log.warning("feed %s failed: %s", feed.name, message)
                continue
            if (
                isinstance(feed, SourceConfig)
                and feed.kind not in {"rss", "atom"}
                and found
            ):
                active_urls = {
                    normalize_url(j.url) for j in found if (j.url or "").strip()
                }
                if active_urls:
                    deactivated = self.db.mark_inactive_missing(feed.name, active_urls)
                    if deactivated:
                        log.info(
                            "source %s: marked %d closed posting(s) inactive",
                            feed.name,
                            deactivated,
                        )
            fetched_total += len(found)
            log.info("feed %s: %d entries", feed.name, len(found))
            jobs.extend(found[:per_feed])
        stats.fetched = fetched_total
        return jobs[:budget]

    # ------------------------------------------------------------------
    def _score_and_sync(self, job: Job, job_id: int, stats: RunStats) -> None:
        if self.ollama is None:
            stats.ai_unavailable += 1
            return
        try:
            ai = self.ollama.score_job(job, self.profile)
        except OllamaError as exc:
            db_id = job.id or job_id
            self.db.set_status(db_id, "ai_failed", str(exc))
            stats.ai_unavailable += 1
            stats.errors.append(f"ai {job.display()}: {exc}")
            log.warning("Ollama scoring failed for %s: %s", job.display(), exc)
            return

        stats.scored += 1
        db_id = job.id or job_id
        if ai.score < self.settings.min_match_score:
            self.db.set_evaluation(db_id, ai, status="scored")
            self.db.mark_rejected(
                db_id,
                f"match score {ai.score} below threshold {self.settings.min_match_score}",
            )
            stats.rejected += 1
            return

        self.db.set_evaluation(db_id, ai, status="scored")
        if self.settings.dry_run:
            log.info("dry-run: would sync %s (score %s)", job.display(), ai.score)
            return
        if self.notion is None:
            log.info("no Notion client; %s left pending sync", job.display())
            return
        try:
            page_id = self.notion.sync(job, ai, self.settings.notion_status)
            self.db.mark_synced(db_id, page_id)
            stats.synced += 1
            log.info("synced %s → %s", job.display(), page_id)
        except Exception as exc:
            self.db.mark_sync_failed(
                db_id,
                f"{type(exc).__name__}: {exc}",
                max_attempts=self.settings.sync_max_attempts,
            )
            stats.sync_failed += 1
            stats.errors.append(f"notion {job.display()}: {type(exc).__name__}: {exc}")
            log.warning("Notion sync failed for %s: %s", job.display(), exc)

    # ------------------------------------------------------------------
    def _recover(self, stats: RunStats) -> None:
        """Retry jobs that were scored but never successfully synced."""
        if self.notion is None or self.settings.dry_run:
            return
        pending = self.db.pending_sync(
            limit=100, max_attempts=self.settings.sync_max_attempts
        )
        if pending:
            log.info("retrying %d pending Notion sync(s)", len(pending))
        for job in pending:
            ai = self.db.get_ai_result(job.id) if job.id else None
            if ai is None:
                self.db.set_status(job.id, "new")
                continue
            try:
                page_id = self.notion.sync(job, ai, self.settings.notion_status)
                self.db.mark_synced(job.id, page_id)
                stats.synced += 1
            except Exception as exc:
                self.db.mark_sync_failed(
                    job.id,
                    f"{type(exc).__name__}: {exc}",
                    max_attempts=self.settings.sync_max_attempts,
                )
                stats.sync_failed += 1
                stats.errors.append(f"notion retry {job.display()}: {type(exc).__name__}: {exc}")
                log.warning("Notion retry failed for %s: %s", job.display(), exc)

    def _retry_scoring(self, stats: RunStats, limit: int = 25) -> None:
        """Re-score jobs left pending by a previous Ollama outage."""
        for job in self.db.pending_scoring(limit=limit):
            if job.id is None:
                continue
            try:
                decision = evaluate(job, self.settings)
                if not decision.eligible:
                    self.db.mark_rejected(job.id, decision.reason_text)
                    stats.rejected += 1
                    continue
                self._score_and_sync(job, job.id, stats)
            except Exception as exc:
                stats.errors.append(f"{job.display()}: {type(exc).__name__}: {exc}")

    def _ingest(self, job: Job, stats: RunStats) -> None:
        normalize_job(job)
        job_id, is_new = self.db.add_job(job)
        job.id = job_id
        if not is_new:
            stats.duplicates += 1
            return
        stats.new += 1

        decision = evaluate(job, self.settings)
        if not decision.eligible:
            self.db.mark_rejected(job_id, decision.reason_text)
            stats.rejected += 1
            log.info("rejected %s: %s", job.display(), decision.reason_text)
            return

        self._score_and_sync(job, job_id, stats)

    # ------------------------------------------------------------------
    def run(self) -> RunStats:
        stats = RunStats()
        run_id = self.db.start_run()
        status = "ok"
        try:
            self._refresh_profile(stats)
            self._recover(stats)
            self._retry_scoring(stats, limit=25)
            jobs = self._fetch_all(stats)
            for job in jobs:
                try:
                    self._ingest(job, stats)
                except Exception as exc:  # isolate per-job failures
                    stats.errors.append(
                        f"{job.display()}: {type(exc).__name__}: {exc}"
                    )
                    log.exception("job processing failed: %s", job.display())
            embed_model = str(getattr(self.settings, "ollama_embed_model", "") or "").strip()
            if self.ollama is not None and embed_model:
                try:
                    indexed = index_job_embeddings(
                        self.db, self.ollama, embed_model, limit=50
                    )
                    if indexed:
                        log.info("indexed %d job embedding(s) (%s)", indexed, embed_model)
                except Exception as exc:
                    log.warning("embedding indexing failed: %s", exc)
        except Exception as exc:
            status = "error"
            stats.errors.append(f"fatal: {type(exc).__name__}: {exc}")
            log.exception("pipeline run failed")
        finally:
            self.db.finish_run(run_id, stats.as_dict(), status=status)
        return stats

    def retry_pending(self, limit: int = 100) -> RunStats:
        """Re-score pending jobs and retry failed Notion syncs without fetching."""
        stats = RunStats()
        run_id = self.db.start_run()
        status = "ok"
        try:
            self._refresh_profile(stats)
            self._recover(stats)
            self._retry_scoring(stats, limit=limit)
        except Exception as exc:
            status = "error"
            stats.errors.append(f"fatal: {type(exc).__name__}: {exc}")
        finally:
            self.db.finish_run(run_id, stats.as_dict(), status=status)
        return stats
