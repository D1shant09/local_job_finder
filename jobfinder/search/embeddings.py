"""Pure-Python embedding similarity and Ollama embedding indexing helpers."""

from __future__ import annotations

import logging
import math

from ..db import Database
from ..models import Job
from ..normalize import content_hash, truncate
from ..ollama_client import OllamaClient, OllamaError

log = logging.getLogger("jobfinder.search.embeddings")


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Compute cosine similarity between two equal-length vectors."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for x, y in zip(a, b):
        dot += x * y
        norm_a += x * x
        norm_b += y * y
    denom = math.sqrt(norm_a) * math.sqrt(norm_b)
    if denom <= 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / denom))


def job_embedding_text(job: Job) -> str:
    """Compact high-signal representation of a job for embedding generation."""
    parts = [
        f"Title: {job.title}",
        f"Company: {job.company}" if job.company else "",
        f"Location: {job.location}" if job.location else "",
        f"Country: {job.country}" if job.country else "",
        f"Work mode: {job.work_mode}" if job.work_mode and job.work_mode != "unknown" else "",
        f"Level: {job.experience_level}" if job.experience_level and job.experience_level != "unknown" else "",
        f"Skills: {', '.join(job.required_skills)}" if job.required_skills else "",
        f"Description: {truncate(job.description, 2000)}" if job.description else "",
    ]
    return "\n".join(p for p in parts if p)


def index_job_embeddings(
    db: Database,
    ollama: OllamaClient | None,
    model: str,
    limit: int = 100,
) -> int:
    """Embed active jobs missing vectors for ``model`` and persist in SQLite.

    Returns the number of jobs embedded. Never raises on Ollama unavailability.
    """
    embed_model = (model or "").strip()
    if ollama is None or not embed_model:
        return 0
    jobs = db.jobs_missing_embeddings(embed_model, limit=limit)
    if not jobs:
        return 0

    indexed = 0
    batch_size = 16
    for start in range(0, len(jobs), batch_size):
        batch = jobs[start : start + batch_size]
        texts = [job_embedding_text(job) for job in batch]
        try:
            vectors = ollama.embed(texts, model=embed_model)
        except OllamaError as exc:
            log.warning("embedding batch skipped (%s): %s", embed_model, exc)
            break
        for job, text, vec in zip(batch, texts, vectors):
            if job.id is not None and vec:
                db.upsert_embedding(
                    job.id, embed_model, content_hash(text), vec
                )
                indexed += 1
    return indexed
