"""End-to-end pipeline: fetch → dedupe → filter → score → sync."""

from __future__ import annotations

import hashlib
import logging

import requests

from .connectors import FetchStats, SourceConfig, fetch_source_with_stats
from .db import Database
from .eligibility import evaluate
from .models import AIResult, Job, RunStats
from .normalize import normalize_job, normalize_url
from .notion_sync import NotionSync
from .ollama_client import OllamaClient, OllamaError
from .search.embeddings import index_job_embeddings
from .sources import Feed, SourceError, fetch_feed_with_stats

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
        self._last_fetch_stats: dict[str, FetchStats] = {}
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
            found, error, fstats = fetch_source_with_stats(
                self.session,
                source,
                timeout=self.settings.http_timeout,
                max_bytes=self.settings.max_feed_bytes,
            )
            self._last_fetch_stats[source.name] = fstats
            return found, error
        found, error, fstats = fetch_feed_with_stats(
            self.session,
            source,
            timeout=self.settings.http_timeout,
            max_bytes=self.settings.max_feed_bytes,
        )
        self._last_fetch_stats[source.name] = fstats
        return found, error

    @staticmethod
    def _allocate_quotas(counts: list[int], budget: int) -> list[int]:
        """Distribute ``budget`` fairly across sources via water-filling.

        Sources with fewer jobs than their share return unused quota to the
        remaining sources instead of silently truncating larger feeds.
        ``budget <= 0`` disables capping and returns all items.
        """
        if budget <= 0 or sum(counts) <= budget:
            return list(counts)

        quotas = [0] * len(counts)
        remaining = budget
        while remaining > 0:
            needy = [i for i, count in enumerate(counts) if quotas[i] < count]
            if not needy:
                break
            share = max(1, remaining // len(needy))
            progressed = False
            for idx in needy:
                if remaining <= 0:
                    break
                take = min(share, counts[idx] - quotas[idx], remaining)
                if take > 0:
                    quotas[idx] += take
                    remaining -= take
                    progressed = True
            if not progressed:
                break
        return quotas

    def _fetch_all(self, stats: RunStats) -> list[Job]:
        self._last_fetch_stats.clear()
        budget = int(self.settings.max_jobs_per_run)
        fetched_batches: list[tuple[Feed | SourceConfig, list[Job]]] = []

        for feed in self.feeds:
            src_kind = getattr(feed, "kind", "rss") or "rss"
            src_stats = stats.source_stats(feed.name, kind=src_kind)
            result = self.fetcher(feed)
            if isinstance(result, tuple) and len(result) == 3:
                found, error, fstats = result
            else:
                found, error = result
                fstats = self._last_fetch_stats.get(feed.name)

            if fstats is not None:
                raw_count = max(fstats.raw_count, len(found))
                for reason, count in fstats.skipped_reasons.items():
                    stats.add_skip(feed.name, f"parse:{reason}", count, kind=src_kind)
            else:
                raw_count = len(found)

            src_stats.fetched += raw_count
            src_stats.parsed += len(found)
            stats.fetched += raw_count
            stats.parsed += len(found)

            if error:
                message = error.error if isinstance(error, SourceError) else str(error)
                err_msg = f"feed {feed.name}: {message}"
                stats.errors.append(err_msg)
                src_stats.errors.append(message)
                log.warning("feed %s failed: %s", feed.name, message)
                continue

            log.info("feed %s: %d entries (raw=%d)", feed.name, len(found), raw_count)
            fetched_batches.append((feed, list(found)))

        quotas = self._allocate_quotas(
            [len(found) for _, found in fetched_batches], budget
        )
        jobs: list[Job] = []
        for (feed, found), quota in zip(fetched_batches, quotas):
            kept = found[:quota]
            dropped = len(found) - len(kept)
            if dropped > 0:
                stats.add_skip(feed.name, "budget_cap", dropped)
                log.info(
                    "feed %s: capped %d job(s) at %d by MAX_JOBS_PER_RUN=%d",
                    feed.name,
                    dropped,
                    quota,
                    budget,
                )

            if (
                isinstance(feed, SourceConfig)
                and feed.kind not in {"rss", "atom"}
                and found
                and dropped == 0
            ):
                active_urls = {
                    normalize_url(j.url) for j in found if (j.url or "").strip()
                }
                active_ext_ids = {
                    j.external_id.strip() for j in found if (j.external_id or "").strip()
                }
                if active_urls:
                    deactivated = self.db.mark_inactive_missing(
                        feed.name, active_urls, active_external_ids=active_ext_ids
                    )
                    if deactivated:
                        src_stats = stats.source_stats(feed.name, kind=feed.kind)
                        src_stats.closed_expired += deactivated
                        stats.closed_expired += deactivated
                        log.info(
                            "source %s: marked %d closed posting(s) inactive",
                            feed.name,
                            deactivated,
                        )
            jobs.extend(kept)
        return jobs

    # ------------------------------------------------------------------
    def _score_and_sync(
        self, job: Job, job_id: int, stats: RunStats, src_name: str = ""
    ) -> None:
        src_stats = stats.source_stats(src_name or job.source or "unknown", kind=job.source_type or "rss")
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
            src_stats.errors.append(f"ai {job.display()}: {exc}")
            log.warning("Ollama scoring failed for %s: %s", job.display(), exc)
            return

        stats.scored += 1
        src_stats.scored += 1
        db_id = job.id or job_id
        if ai.score < self.settings.min_match_score:
            self.db.set_evaluation(db_id, ai, status="scored")
            self.db.mark_rejected(
                db_id,
                f"match score {ai.score} below threshold {self.settings.min_match_score}",
            )
            stats.rejected += 1
            src_stats.rejected += 1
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
            src_stats.synced += 1
            log.info("synced %s → %s", job.display(), page_id)
        except Exception as exc:
            self.db.mark_sync_failed(
                db_id,
                f"{type(exc).__name__}: {exc}",
                max_attempts=self.settings.sync_max_attempts,
            )
            stats.sync_failed += 1
            err_msg = f"notion {job.display()}: {type(exc).__name__}: {exc}"
            stats.errors.append(err_msg)
            src_stats.errors.append(err_msg)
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
        src_name = job.source or "unknown"
        src_kind = job.source_type or "rss"
        src_stats = stats.source_stats(src_name, kind=src_kind)
        if not (job.title or "").strip() or not (job.url or "").strip():
            stats.add_skip(src_name, "missing_title_or_url", kind=src_kind)
            return
        try:
            normalize_job(job)
        except Exception as exc:
            stats.normalization_failed += 1
            src_stats.normalization_failed += 1
            stats.add_skip(src_name, f"normalization_failed:{type(exc).__name__}", kind=src_kind)
            err_msg = f"normalize {job.display()}: {type(exc).__name__}: {exc}"
            stats.errors.append(err_msg)
            src_stats.errors.append(err_msg)
            log.warning("normalization failed for %s: %s", job.display(), exc)
            return

        upsert = self.db.upsert_job(job, max_age_days=self.settings.max_age_days)
        job_id = upsert.job_id
        job.id = job_id

        if not upsert.is_new:
            stats.duplicates += 1
            stats.exact_duplicates += 1
            src_stats.exact_duplicates += 1
            if upsert.outcome in {"updated", "reopened"}:
                stats.updated += 1
                src_stats.updated += 1
            if upsert.reopened:
                stats.reopened += 1
                src_stats.reopened += 1
            # Avoid duplicate AI scoring or redundant re-rejection on unchanged jobs.
            already_scored = self.db.has_ai_evaluation(job_id)
            should_reeval = upsert.content_changed or (
                upsert.reopened
                and not already_scored
                and upsert.previous_status != "rejected"
            )
            if should_reeval:
                decision = evaluate(job, self.settings)
                if not decision.eligible:
                    self.db.mark_rejected(job_id, decision.reason_text)
                    stats.rejected += 1
                    src_stats.rejected += 1
                    log.info("rejected %s: %s", job.display(), decision.reason_text)
                    return
                stats.eligible_for_ai += 1
                src_stats.eligible_for_ai += 1
                self._score_and_sync(job, job_id, stats, src_name=src_name)
            return

        stats.new += 1
        stats.inserted += 1
        src_stats.new += 1
        src_stats.inserted += 1
        if upsert.probable_duplicate_of is not None:
            stats.probable_duplicates += 1
            src_stats.probable_duplicates += 1

        decision = evaluate(job, self.settings)
        if not decision.eligible:
            self.db.mark_rejected(job_id, decision.reason_text)
            stats.rejected += 1
            src_stats.rejected += 1
            log.info("rejected %s: %s", job.display(), decision.reason_text)
            return

        stats.eligible_for_ai += 1
        src_stats.eligible_for_ai += 1
        self._score_and_sync(job, job_id, stats, src_name=src_name)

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
            expired = self.db.mark_expired(self.settings.max_age_days)
            if expired:
                stats.closed_expired += expired
                log.info("marked %d expired job(s) inactive", expired)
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
