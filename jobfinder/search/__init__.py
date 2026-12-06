"""Job-aware natural-language, FTS5 and semantic search."""

from .embeddings import cosine_similarity, index_job_embeddings, job_embedding_text
from .engine import SearchEngine, SearchResponse, SearchResult
from .query_parser import SearchQuery, parse_search_query

__all__ = [
    "SearchEngine",
    "SearchQuery",
    "SearchResponse",
    "SearchResult",
    "cosine_similarity",
    "index_job_embeddings",
    "job_embedding_text",
    "parse_search_query",
]
