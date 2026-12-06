import os
import sqlite3
import tempfile
import unittest

from jobfinder.db import SCHEMA_VERSION, Database
from jobfinder.models import Job
from jobfinder.ollama_client import OllamaClient, OllamaError
from jobfinder.search import (
    SearchEngine,
    cosine_similarity,
    index_job_embeddings,
    parse_search_query,
)


class FakeEmbedOllama:
    def __init__(self, vectors_by_substr, fail=False):
        self.vectors_by_substr = vectors_by_substr
        self.fail = fail
        self.calls = 0

    def embed(self, texts, model=None):
        self.calls += 1
        if self.fail:
            raise OllamaError("ollama embed unavailable")
        items = [texts] if isinstance(texts, str) else list(texts)
        out = []
        for t in items:
            low = t.casefold()
            vec = [0.0, 0.0, 1.0]
            for substr, target_vec in self.vectors_by_substr.items():
                if substr.casefold() in low:
                    vec = list(target_vec)
                    break
            out.append(vec)
        return out


class QueryParserTests(unittest.TestCase):
    def test_parses_prompt_example_query(self):
        q = parse_search_query(
            "Find entry-level Python developer jobs in India, remote or hybrid, "
            "requiring less than 2 years of experience."
        )
        self.assertIn("python", q.skills)
        self.assertIn("python developer", q.role_terms)
        self.assertIn("India", q.countries)
        self.assertEqual(set(q.work_modes), {"remote", "hybrid"})
        self.assertIn("entry", q.seniority)
        self.assertEqual(q.max_years, 2)
        self.assertIn("python", q.fts_terms)
        self.assertIn("developer", q.fts_terms)
        self.assertNotIn("requiring", q.fts_terms)

    def test_parses_experience_ranges_and_seniority(self):
        q = parse_search_query("Senior Go & Kubernetes engineer in Berlin onsite 5+ years")
        self.assertEqual(q.min_years, 5)
        self.assertIsNone(q.max_years)
        self.assertIn("senior", q.seniority)
        self.assertIn("onsite", q.work_modes)
        self.assertIn("Germany", q.countries)
        self.assertEqual(set(q.skills), {"go", "kubernetes"})

        q2 = parse_search_query("Backend intern 0-1 years full-time Bengaluru")
        self.assertEqual(q2.min_years, 0)
        self.assertEqual(q2.max_years, 1)
        self.assertIn("intern", q2.seniority)
        self.assertIn("Full-time", q2.employment_types)
        self.assertIn("India", q2.countries)


class SearchEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "search.db")
        self.db = Database(self.path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _seed(self):
        jobs = [
            Job(
                title="Junior Python Developer",
                url="https://ex.com/1",
                company="IndiTech",
                location="Bengaluru, India (Hybrid)",
                description="Python, FastAPI, PostgreSQL. 0-2 years of experience.",
                posted_at="2026-12-05",
            ),
            Job(
                title="Entry-Level Python Backend Engineer",
                url="https://ex.com/2",
                company="CloudCo",
                location="Remote - India",
                description="Build backend APIs in Python and SQL. 1 year experience.",
                posted_at="2026-12-04",
            ),
            Job(
                title="Senior Python Architect",
                url="https://ex.com/3",
                company="IndiTech",
                location="Bengaluru, India (Hybrid)",
                description="Requires 8+ years of experience leading Python microservices.",
                posted_at="2026-12-05",
            ),
            Job(
                title="Junior Python Developer",
                url="https://ex.com/4",
                company="IndiTech",
                location="Pune, India",
                description="On-site only in Pune office. 1 year Python experience.",
                work_mode="onsite",
                posted_at="2026-12-05",
            ),
            Job(
                title="Junior Python Developer",
                url="https://ex.com/5",
                company="USCorp",
                location="Austin, TX (Remote)",
                description="Python developer, 0-2 years experience. US only.",
                posted_at="2026-12-05",
            ),
            Job(
                title="Junior Java Developer",
                url="https://ex.com/6",
                company="JavaShop",
                location="Hyderabad, India (Remote)",
                description="Spring Boot and Java microservices. 0-2 years experience.",
                posted_at="2026-12-05",
            ),
        ]
        ids = []
        for j in jobs:
            jid, _ = self.db.add_job(j)
            ids.append(jid)
        return ids

    def test_hybrid_search_filters_and_explains_matches(self):
        ids = self._seed()
        engine = SearchEngine(self.db)
        resp = engine.search(
            "Find entry-level Python developer jobs in India, remote or hybrid, "
            "requiring less than 2 years of experience."
        )
        matched_ids = [r.job.id for r in resp.results]
        # Jobs 1 & 2 match all criteria; 3 is senior/8+ yrs; 4 is onsite; 5 is US; 6 is Java.
        self.assertEqual(set(matched_ids), {ids[0], ids[1]})
        for res in resp.results:
            self.assertGreater(res.score, 0)
            reasons = " | ".join(res.match_reasons).lower()
            self.assertIn("python", reasons)
            self.assertIn("india", reasons)

    def test_fts5_punctuation_queries_are_safe_and_triggers_work(self):
        jid, _ = self.db.add_job(
            Job(
                title="C++ Systems Engineer",
                url="https://ex.com/cpp",
                company="SysCo",
                location="Remote",
                description="Low-latency C++ and Node.js tooling.",
            )
        )
        scores = self.db.fts_search(["c++", "node.js", "C++ OR ("])
        self.assertIn(jid, scores)

        # Inactive jobs excluded by default, included when requested
        self.db.mark_inactive_missing("other", set())
        with self.db._write() as conn:
            conn.execute("UPDATE jobs SET is_active = 0 WHERE id = ?", (jid,))
        engine = SearchEngine(self.db)
        self.assertEqual(engine.search("C++ engineer").results, [])
        self.assertEqual(len(engine.search("C++ engineer", include_inactive=True).results), 1)

    def test_semantic_search_with_ollama_embeddings_and_graceful_fallback(self):
        ids = self._seed()
        # Give job 1 (Python) high cosine alignment with query, and even add a job
        # whose title uses synonyms ("Backend Software Crafter") found via semantic vector.
        synonym_id, _ = self.db.add_job(
            Job(
                title="Junior Backend Crafter",
                url="https://ex.com/syn",
                company="IndiTech",
                location="Bengaluru, India (Hybrid)",
                description="Entry-level server-side API engineering. 1 year experience.",
            )
        )
        fake = FakeEmbedOllama(
            {
                "python": [1.0, 0.0, 0.0],
                "crafter": [0.95, 0.05, 0.0],
                "java": [0.0, 1.0, 0.0],
            }
        )
        indexed = index_job_embeddings(self.db, fake, model="nomic-embed-text")
        self.assertEqual(indexed, 7)

        engine = SearchEngine(self.db, ollama=fake, embed_model="nomic-embed-text")
        resp = engine.search("entry-level Python developer in India remote or hybrid <2 years")
        self.assertTrue(resp.used_semantic)
        result_ids = [r.job.id for r in resp.results]
        self.assertIn(ids[0], result_ids)
        self.assertIn(synonym_id, result_ids)
        self.assertTrue(
            any("semantic similarity" in reason for reason in resp.results[0].match_reasons)
        )

        # Graceful fallback if Ollama embedding call fails
        broken_engine = SearchEngine(
            self.db,
            ollama=FakeEmbedOllama({}, fail=True),
            embed_model="nomic-embed-text",
        )
        fallback_resp = broken_engine.search(
            "entry-level Python developer in India remote or hybrid <2 years"
        )
        self.assertFalse(fallback_resp.used_semantic)
        self.assertIn(ids[0], [r.job.id for r in fallback_resp.results])

    def test_ollama_client_embed_and_legacy_fallback(self):
        class FakeResp:
            def __init__(self, code, data):
                self.status_code = code
                self._data = data
                self.text = str(data)

            def raise_for_status(self):
                if self.status_code >= 400:
                    import requests
                    err = requests.HTTPError(f"HTTP {self.status_code}")
                    err.response = self
                    raise err

            def json(self):
                return self._data

        class FakeSess:
            def __init__(self, fn):
                self.fn = fn

            def post(self, url, json=None, timeout=None):
                return self.fn(url, json)

        # Modern /api/embed
        c1 = OllamaClient(
            "http://localhost:11434",
            "qwen2.5:7b",
            session=FakeSess(lambda u, p: FakeResp(200, {"embeddings": [[0.1, 0.2]]})),
        )
        self.assertEqual(c1.embed("hello", model="nomic-embed-text"), [[0.1, 0.2]])

        # Legacy /api/embeddings fallback when /api/embed returns 404
        def legacy_handler(url, payload):
            if url.endswith("/api/embed"):
                return FakeResp(404, {"error": "not found"})
            return FakeResp(200, {"embedding": [0.3, 0.4]})

        c2 = OllamaClient(
            "http://localhost:11434",
            "qwen2.5:7b",
            session=FakeSess(legacy_handler),
        )
        self.assertEqual(c2.embed(["a", "b"], model="nomic-embed-text"), [[0.3, 0.4], [0.3, 0.4]])
        self.assertAlmostEqual(cosine_similarity([1.0, 0.0], [1.0, 0.0]), 1.0)

    def test_v2_to_v3_migration_rebuilds_fts_for_existing_rows(self):
        v2_path = os.path.join(self.tmp.name, "legacy_v2.db")
        # Create a v2-like DB without FTS5
        conn = sqlite3.connect(v2_path)
        conn.executescript(
            """
            CREATE TABLE jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT NOT NULL UNIQUE,
                url TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                company TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                job_type TEXT NOT NULL DEFAULT '',
                salary TEXT NOT NULL DEFAULT '',
                posted_at TEXT,
                external_id TEXT NOT NULL DEFAULT '',
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'new',
                reject_reason TEXT,
                ai_score INTEGER,
                ai_eligible INTEGER,
                ai_summary TEXT,
                ai_skills_matched TEXT,
                ai_skills_missing TEXT,
                ai_experience TEXT,
                notion_page_id TEXT,
                sync_attempts INTEGER NOT NULL DEFAULT 0,
                next_retry_at TEXT,
                last_error TEXT,
                job_id TEXT NOT NULL DEFAULT 'uuid-1',
                source_type TEXT NOT NULL DEFAULT 'rss',
                original_url TEXT NOT NULL DEFAULT 'https://ex.com/v2',
                application_url TEXT NOT NULL DEFAULT 'https://ex.com/v2',
                country TEXT NOT NULL DEFAULT 'India',
                work_mode TEXT NOT NULL DEFAULT 'remote',
                employment_type TEXT NOT NULL DEFAULT 'Full-time',
                experience_level TEXT NOT NULL DEFAULT 'entry',
                required_skills TEXT NOT NULL DEFAULT '["python"]',
                salary_min REAL,
                salary_max REAL,
                currency TEXT NOT NULL DEFAULT '',
                posted_date TEXT,
                is_active INTEGER NOT NULL DEFAULT 1,
                description_hash TEXT NOT NULL DEFAULT 'abc'
            );
            CREATE TABLE runs (id INTEGER PRIMARY KEY, started_at TEXT NOT NULL);
            CREATE TABLE profile_cache (cache_key TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at TEXT NOT NULL);
            PRAGMA user_version = 2;
            """
        )
        conn.execute(
            """
            INSERT INTO jobs (fingerprint, url, title, company, location, description, first_seen, last_seen)
            VALUES ('fp-v2', 'https://ex.com/v2', 'Junior Python Developer', 'OldCo', 'Remote - India',
                    'Python and FastAPI', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')
            """
        )
        conn.commit()
        conn.close()

        migrated = Database(v2_path)
        try:
            self.assertEqual(
                migrated.conn.execute("PRAGMA user_version").fetchone()[0],
                SCHEMA_VERSION,
            )
            hits = migrated.fts_search(["python"])
            self.assertIn(1, hits)
        finally:
            migrated.close()


if __name__ == "__main__":
    unittest.main()
