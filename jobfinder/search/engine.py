"""Job-aware hybrid search engine (FTS5 + structured filters + Ollama embeddings)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..db import Database
from ..eligibility import _LOCATION_ALIASES, required_years
from ..models import Job
from ..normalize import extract_country, text_similarity
from ..ollama_client import OllamaClient, OllamaError
from .embeddings import cosine_similarity
from .query_parser import SearchQuery, parse_search_query

_SENIORITY_COMPATIBLE = {
    "intern": {"intern"},
    "entry": {"entry", "intern"},
    "mid": {"mid"},
    "senior": {"senior"},
    "lead": {"lead", "senior"},
}


@dataclass
class SearchResult:
    job: Job
    score: float
    match_reasons: list[str] = field(default_factory=list)
    score_breakdown: dict[str, float] = field(default_factory=dict)


@dataclass
class SearchResponse:
    query: SearchQuery
    results: list[SearchResult] = field(default_factory=list)
    used_semantic: bool = False
    total_evaluated: int = 0


def _location_matches_query(job: Job, parsed: SearchQuery) -> tuple[bool, str]:
    if not parsed.countries and not parsed.locations:
        return True, ""

    loc = (job.location or "").casefold()
    country = (job.country or "").casefold()

    for wanted_country in parsed.countries:
        wc = wanted_country.casefold()
        if country == wc:
            return True, f"country: {wanted_country}"
        aliases = _LOCATION_ALIASES.get(wc, (wc,))
        if any(
            re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", loc)
            for tok in aliases
        ):
            return True, f"location matches {wanted_country}"

    for wanted_loc in parsed.locations:
        wl = wanted_loc.casefold()
        if wl in loc or (country and wl == country):
            return True, f"location: {wanted_loc}"
        inferred = extract_country(wanted_loc).casefold()
        if inferred and country == inferred:
            return True, f"country: {job.country}"

    return False, ""


def _work_mode_matches(job: Job, parsed: SearchQuery) -> tuple[bool, str]:
    if not parsed.work_modes:
        return True, ""
    mode = (job.work_mode or "unknown").casefold()
    if mode in {m.casefold() for m in parsed.work_modes}:
        return True, f"work mode: {mode}"
    # Check raw location/title text as fallback when work_mode was unknown
    if mode in {"", "unknown"}:
        text = f"{job.location} {job.title}".casefold()
        for wanted in parsed.work_modes:
            if wanted.casefold() in text:
                return True, f"work mode: {wanted}"
    return False, ""


def _experience_matches(job: Job, parsed: SearchQuery) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    level = (job.experience_level or "unknown").casefold()
    job_years = required_years(f"{job.title}\n{(job.description or '')[:2000]}")

    if parsed.seniority:
        allowed_levels: set[str] = set()
        for s in parsed.seniority:
            allowed_levels.update(_SENIORITY_COMPATIBLE.get(s.casefold(), {s.casefold()}))

        if level != "unknown":
            if level not in allowed_levels:
                return False, []
            reasons.append(f"seniority: {level}")
        else:
            # Unknown seniority: allow entry/mid only when stated years don't exceed ceiling
            if "entry" in allowed_levels and job_years is not None and job_years > 2:
                return False, []
            if "intern" in allowed_levels and "intern" not in job.title.casefold():
                return False, []

    if parsed.max_years is not None:
        if job_years is not None and job_years > parsed.max_years:
            return False, []
        if job_years is None and level in {"senior", "lead"} and parsed.max_years <= 2:
            return False, []
        if job_years is not None:
            reasons.append(f"experience: {job_years} yrs (<= {parsed.max_years})")
        elif level in {"entry", "intern"}:
            reasons.append(f"experience: {level} level")

    if parsed.min_years is not None:
        if job_years is not None and job_years < parsed.min_years:
            return False, []
        if job_years is not None:
            reasons.append(f"experience: {job_years}+ yrs (>= {parsed.min_years})")

    return True, reasons


def _employment_matches(job: Job, parsed: SearchQuery) -> tuple[bool, str]:
    if not parsed.employment_types:
        return True, ""
    emp = (job.employment_type or job.job_type or "").casefold()
    wanted = {e.casefold() for e in parsed.employment_types}
    if emp in wanted:
        return True, f"employment type: {job.employment_type or job.job_type}"
    return False, ""


class SearchEngine:
    """Hybrid job search combining SQLite FTS5, structured filters and embeddings."""

    def __init__(
        self,
        db: Database,
        ollama: OllamaClient | None = None,
        embed_model: str = "",
    ) -> None:
        self.db = db
        self.ollama = ollama
        self.embed_model = (embed_model or "").strip()

    def _query_embedding(self, query_text: str) -> list[float] | None:
        if self.ollama is None or not self.embed_model or not query_text.strip():
            return None
        try:
            vectors = self.ollama.embed(query_text, model=self.embed_model)
            return vectors[0] if vectors else None
        except OllamaError:
            return None

    def search(
        self,
        query: str | SearchQuery,
        *,
        limit: int = 20,
        include_inactive: bool = False,
        use_semantic: bool = True,
        min_score: float = 0.0,
    ) -> SearchResponse:
        parsed = parse_search_query(query) if isinstance(query, str) else query

        candidates = self.db.query_jobs(
            include_inactive=include_inactive,
            work_modes=parsed.work_modes or None,
            employment_types=parsed.employment_types or None,
            limit=1000,
        )

        fts_terms = parsed.fts_terms or (
            [parsed.raw_query] if parsed.raw_query else []
        )
        fts_scores = self.db.fts_search(fts_terms, limit=500) if fts_terms else {}

        embeddings_map: dict[int, list[float]] = {}
        query_vec: list[float] | None = None
        if use_semantic and self.ollama is not None and self.embed_model:
            embeddings_map = self.db.get_embeddings(self.embed_model)
            if embeddings_map:
                query_vec = self._query_embedding(parsed.raw_query)

        semantic_active = query_vec is not None and bool(embeddings_map)

        results: list[SearchResult] = []
        evaluated = 0
        for job in candidates:
            evaluated += 1
            loc_ok, loc_reason = _location_matches_query(job, parsed)
            if not loc_ok:
                continue
            mode_ok, mode_reason = _work_mode_matches(job, parsed)
            if not mode_ok:
                continue
            exp_ok, exp_reasons = _experience_matches(job, parsed)
            if not exp_ok:
                continue
            emp_ok, emp_reason = _employment_matches(job, parsed)
            if not emp_ok:
                continue

            reasons: list[str] = []
            if loc_reason:
                reasons.append(loc_reason)
            if mode_reason:
                reasons.append(mode_reason)
            reasons.extend(exp_reasons)
            if emp_reason:
                reasons.append(emp_reason)

            # Skill matching
            job_skills = {s.casefold() for s in job.required_skills}
            job_text_lower = f"{job.title}\n{job.description}".casefold()
            matched_skills: list[str] = []
            for sk in parsed.skills:
                sk_low = sk.casefold()
                if sk_low in job_skills or re.search(
                    rf"(?<![a-z0-9]){re.escape(sk_low)}(?![a-z0-9])", job_text_lower
                ):
                    matched_skills.append(sk)
            skill_score = (
                len(matched_skills) / len(parsed.skills) if parsed.skills else 0.0
            )
            if matched_skills:
                reasons.append(f"skills matched: {', '.join(matched_skills)}")

            # Role/title matching
            title_lower = job.title.casefold()
            role_score = 0.0
            matched_roles: list[str] = []
            for role in parsed.role_terms:
                if role.casefold() in title_lower:
                    role_score = max(role_score, 1.0)
                    matched_roles.append(role)
                else:
                    sim = text_similarity(role, job.title)
                    if sim >= 0.45:
                        role_score = max(role_score, sim)
            if matched_roles:
                reasons.append(f"title matches role: {', '.join(matched_roles[:2])}")

            # FTS5 BM25
            fts_score = fts_scores.get(job.id or -1, 0.0)
            if fts_score > 0:
                reasons.append("full-text relevance match")

            # Structured filter satisfaction bonus
            structured_checks = [
                bool(loc_reason),
                bool(mode_reason),
                bool(exp_reasons),
                bool(emp_reason),
            ]
            active_filters = sum(
                [
                    bool(parsed.countries or parsed.locations),
                    bool(parsed.work_modes),
                    bool(parsed.seniority or parsed.max_years is not None or parsed.min_years is not None),
                    bool(parsed.employment_types),
                ]
            )
            structured_score = (
                sum(1 for x in structured_checks if x) / active_filters
                if active_filters > 0
                else 0.5
            )

            # Semantic similarity
            sem_score = 0.0
            has_sem_for_job = False
            if semantic_active and job.id in embeddings_map and query_vec is not None:
                raw_cos = cosine_similarity(query_vec, embeddings_map[job.id])
                sem_score = max(0.0, (raw_cos + 1.0) / 2.0)
                has_sem_for_job = True
                if raw_cos >= 0.35:
                    reasons.append(f"semantic similarity: {raw_cos:.2f}")

            # When explicit skills are requested, require at least one skill match
            # unless semantic search finds a very strong conceptual match.
            if parsed.skills and skill_score == 0.0:
                if not (has_sem_for_job and sem_score >= 0.85):
                    continue

            # When query has explicit text/skill requirements, skip unrelated jobs.
            if (parsed.skills or parsed.fts_terms) and (
                fts_score == 0.0
                and skill_score == 0.0
                and role_score == 0.0
                and (not has_sem_for_job or sem_score < 0.65)
            ):
                continue

            if has_sem_for_job:
                total = (
                    0.30 * fts_score
                    + 0.25 * skill_score
                    + 0.20 * role_score
                    + 0.10 * structured_score
                    + 0.15 * sem_score
                ) * 100.0
            else:
                total = (
                    0.35 * fts_score
                    + 0.30 * skill_score
                    + 0.25 * role_score
                    + 0.10 * structured_score
                ) * 100.0

            final_score = round(min(100.0, max(0.0, total)), 2)
            if final_score < min_score:
                continue

            results.append(
                SearchResult(
                    job=job,
                    score=final_score,
                    match_reasons=reasons,
                    score_breakdown={
                        "fts": round(fts_score, 3),
                        "skills": round(skill_score, 3),
                        "role": round(role_score, 3),
                        "structured": round(structured_score, 3),
                        "semantic": round(sem_score, 3) if has_sem_for_job else 0.0,
                    },
                )
            )

        results.sort(key=lambda r: (r.score, r.job.posted_date or ""), reverse=True)
        return SearchResponse(
            query=parsed,
            results=results[:limit],
            used_semantic=semantic_active,
            total_evaluated=evaluated,
        )
