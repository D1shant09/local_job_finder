import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch

import requests

from jobfinder.cli import main as cli_main
from jobfinder.config import Settings
from jobfinder.connectors import SourceConfig
from jobfinder.db import Database
from jobfinder.models import AIResult
from jobfinder.pipeline import Pipeline
from jobfinder.search import SearchEngine
from jobfinder.sources import Feed


class FakeHTTPResponse:
    def __init__(self, status_code=200, payload=None, raw_bytes=None):
        self.status_code = status_code
        self.headers = {}
        if raw_bytes is not None:
            self._bytes = raw_bytes
        else:
            self._bytes = json.dumps(payload or {}).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            err = requests.HTTPError(f"HTTP {self.status_code}")
            err.response = self
            raise err

    def iter_content(self, chunk_size=65536):
        yield self._bytes


class FakeHTTPSession:
    def __init__(self, router):
        self.router = router

    def request(self, method, url, **kwargs):
        return self.router(method, url, **kwargs)

    def get(self, url, **kwargs):
        return self.router("GET", url, **kwargs)


class FakeFullOllama:
    def __init__(self):
        self.embed_calls = 0
        self.score_calls = 0

    def extract_profile(self, resume):
        return {
            "skills": ["python", "sql"],
            "target_roles": ["python developer"],
            "years_experience": 1,
            "seniority": "entry",
            "locations": ["India", "Remote"],
        }

    def score_job(self, job, profile):
        self.score_calls += 1
        return AIResult(
            score=92,
            eligible=True,
            summary=f"Strong fit for {job.title}",
            skills_matched=["python"],
            skills_missing=[],
            job_type="Full-time",
            experience="0-2 years",
        )

    def embed(self, texts, model=None):
        self.embed_calls += 1
        items = [texts] if isinstance(texts, str) else list(texts)
        return [[0.8, 0.2, 0.1] for _ in items]


class FakeNotion:
    def __init__(self):
        self.synced_urls = []

    def sync(self, job, ai, status=None):
        self.synced_urls.append(job.url)
        return f"page-{len(self.synced_urls)}"


class EndToEndIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "integration.db"
        self.feeds_path = Path(self.tmp.name) / "feeds.json"
        self.sources_path = Path(self.tmp.name) / "sources.json"
        self.feeds_path.write_text(json.dumps({"feeds": []}), encoding="utf-8")
        self.sources_path.write_text(json.dumps({"sources": []}), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _settings(self, **overrides):
        base = dict(
            notion_token="ntn_test",
            notion_database_id="a" * 32,
            db_path=self.db_path,
            feeds_file=self.feeds_path,
            sources_file=self.sources_path,
            ollama_embed_model="nomic-embed-text",
            allowed_locations=["remote", "india"],
            max_age_days=3650,
            max_years_experience=2,
            min_match_score=70,
            max_jobs_per_run=50,
            http_timeout=5.0,
        )
        base.update(overrides)
        return Settings(**base)

    def test_full_pipeline_mixed_sources_dedupe_sync_and_search(self):
        today = date.today().isoformat()
        gh_jobs = {
            "jobs": [
                {
                    "id": 101,
                    "title": "Junior Python Developer",
                    "absolute_url": "https://boards.greenhouse.io/acme/jobs/101?gh_src=feed",
                    "location": {"name": "Bengaluru, India (Hybrid)"},
                    "updated_at": today,
                    "content": "<p>Entry-level Python, FastAPI, PostgreSQL. 0-2 years experience.</p>",
                },
                {
                    "id": 102,
                    "title": "Senior Staff Architect",
                    "absolute_url": "https://boards.greenhouse.io/acme/jobs/102",
                    "location": {"name": "Bengaluru, India"},
                    "updated_at": today,
                    "content": "<p>Requires 10+ years experience.</p>",
                },
            ]
        }
        lever_jobs = [
            {
                "id": "lev-1",
                "text": "Junior Python Developer",
                # Exact URL duplicate of GH job? No, different URL, same company/title/location ->
                # Wait: GH had id=101, Lever has id=lev-1 and DIFFERENT description -> NOT merged!
                "hostedUrl": "https://jobs.lever.co/acme/lev-1",
                "applyUrl": "https://jobs.lever.co/acme/lev-1/apply",
                "workplaceType": "remote",
                "categories": {"location": "Remote - India", "commitment": "Full-time"},
                "descriptionPlain": "Data engineering in Python, Airflow, Spark and SQL. 1 year experience.",
            }
        ]
        rss_xml = f"""<?xml version="1.0"?><rss version="2.0"><channel><title>Board</title>
        <item>
            <title>Acme: Junior Python Developer</title>
            <link>https://boards.greenhouse.io/acme/jobs/101?utm_source=rss</link>
            <description>Python FastAPI mirror</description>
        </item>
        </channel></rss>""".encode("utf-8")

        def router(method, url, **kwargs):
            if "boards-api.greenhouse.io" in url:
                return FakeHTTPResponse(200, payload=gh_jobs)
            if "api.lever.co" in url:
                return FakeHTTPResponse(200, payload=lever_jobs)
            if "rss.example" in url:
                return FakeHTTPResponse(200, raw_bytes=rss_xml)
            return FakeHTTPResponse(404)

        sources = [
            SourceConfig(name="GH: Acme", kind="greenhouse", identifier="acme", company="Acme"),
            SourceConfig(name="Lever: Acme", kind="lever", identifier="acme", company="Acme"),
            Feed(name="RSS Board", url="https://rss.example/jobs.xml"),
        ]

        db = Database(self.db_path)
        ollama = FakeFullOllama()
        notion = FakeNotion()
        try:
            pipeline = Pipeline(
                self._settings(),
                db,
                sources,
                ollama=ollama,
                notion=notion,
                session=FakeHTTPSession(router),
            )
            stats = pipeline.run()

            # 2 from GH + 1 from Lever + 1 RSS canonical URL duplicate of GH-101
            self.assertEqual(stats.fetched, 4)
            self.assertEqual(stats.new, 3)
            self.assertEqual(stats.duplicates, 1)
            self.assertEqual(stats.rejected, 1)  # Senior Staff Architect
            self.assertEqual(stats.scored, 2)
            self.assertEqual(stats.synced, 2)
            self.assertEqual(ollama.embed_calls, 1)

            engine = SearchEngine(db, ollama=ollama, embed_model="nomic-embed-text")
            resp = engine.search(
                "Find entry-level Python developer jobs in India, remote or hybrid, "
                "requiring less than 2 years of experience."
            )
            self.assertEqual(len(resp.results), 2)
            self.assertTrue(resp.used_semantic)

            # Second run: GH removes job 101 -> marked inactive and excluded from default search
            gh_jobs["jobs"] = [gh_jobs["jobs"][1]]
            pipeline.run()
            inactive_job = db.get_job(1)
            self.assertFalse(inactive_job.is_active)
            active_only = engine.search("Python developer India remote or hybrid <2 years")
            self.assertEqual(len(active_only.results), 1)
            with_inactive = engine.search(
                "Python developer India remote or hybrid <2 years",
                include_inactive=True,
            )
            self.assertEqual(len(with_inactive.results), 2)
        finally:
            db.close()

    def test_cli_search_reindex_and_sources_commands(self):
        self.feeds_path.write_text(
            json.dumps({"feeds": [{"name": "TestRSS", "url": "https://ex.com/rss", "enabled": True}]}),
            encoding="utf-8",
        )
        self.sources_path.write_text(
            json.dumps(
                {
                    "sources": [
                        {"name": "GH Acme", "kind": "greenhouse", "identifier": "acme", "enabled": True}
                    ]
                }
            ),
            encoding="utf-8",
        )
        db = Database(self.db_path)
        from jobfinder.models import Job

        db.add_job(
            Job(
                title="Entry-level Python Developer",
                url="https://ex.com/py",
                company="PyCo",
                location="Bengaluru, India (Hybrid)",
                description="Python, SQL, Docker. 0-2 years experience.",
            )
        )
        db.close()

        env = {
            "NOTION_TOKEN": "ntn_test",
            "NOTION_DATABASE_ID": "a" * 32,
            "DB_PATH": str(self.db_path),
            "FEEDS_FILE": str(self.feeds_path),
            "SOURCES_FILE": str(self.sources_path),
            "OLLAMA_EMBED_MODEL": "",
            "RESUME_PATH": "",
            "SCHEDULE_TIMEZONE": "UTC",
        }
        with patch.dict(os.environ, env, clear=False):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "search",
                        "--json",
                        "entry-level Python developer in India hybrid <2 years",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(len(payload["results"]), 1)
            self.assertEqual(payload["results"][0]["company"], "PyCo")

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main(["reindex"])
            self.assertEqual(rc2, 0)
            self.assertIn("rebuilt FTS5", buf2.getvalue())

            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = cli_main(["sources"])
            self.assertEqual(rc3, 0)
            self.assertIn("GH Acme", buf3.getvalue())
            self.assertIn("TestRSS", buf3.getvalue())

            settings = Settings.from_env()
            self.assertEqual(settings.sources_file, self.sources_path)
            self.assertEqual(settings.validate(), [])


if __name__ == "__main__":
    unittest.main()
