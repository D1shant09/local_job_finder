import os
import tempfile
import unittest
from datetime import date
from pathlib import Path

from jobfinder.config import Settings
from jobfinder.db import Database
from jobfinder.models import AIResult, Job
from jobfinder.pipeline import Pipeline
from jobfinder.sources import Feed


class FakeOllama:
    def __init__(self, score=90, fail=False, derived=None):
        self.score = score
        self.fail = fail
        self.calls = 0
        self.extract_calls = 0
        self.last_profile = None
        self.derived = derived or {
            "skills": ["python", "sql"],
            "target_roles": ["backend engineer"],
            "years_experience": 2,
            "seniority": "junior",
            "locations": ["Remote"],
        }

    def extract_profile(self, resume):
        self.extract_calls += 1
        if self.fail:
            from jobfinder.ollama_client import OllamaError

            raise OllamaError("profile model exploded")
        return dict(self.derived)

    def score_job(self, job, profile):
        self.calls += 1
        self.last_profile = profile
        if self.fail:
            from jobfinder.ollama_client import OllamaError

            raise OllamaError("model exploded")
        return AIResult(
            score=self.score,
            eligible=True,
            summary="fit",
            skills_matched=["python"],
            skills_missing=[],
            job_type="Full-time",
            experience="0-2 years",
        )


class FakeNotion:
    def __init__(self, fail=False):
        self.fail = fail
        self.pages = []
        self.calls = []

    def sync(self, job, ai, status=None):
        self.calls.append(job.title)
        if self.fail:
            raise RuntimeError("notion down")
        page_id = f"page-{len(self.pages) + 1}"
        self.pages.append(page_id)
        return page_id


def make_settings(tmp, **overrides):
    values = dict(
        notion_token="ntn_test",
        notion_database_id="0" * 32,
        db_path=Path(tmp) / "jobs.db",
        feeds_file=Path(tmp) / "feeds.json",
        allowed_locations=["remote"],
        max_age_days=3650,
        min_match_score=70,
        max_jobs_per_run=100,
        http_timeout=5,
        max_feed_bytes=1_000_000,
        notion_status="Not started",
        dry_run=False,
    )
    values.update(overrides)
    return Settings(**values)


def make_job(title, url, company="Acme", location="Remote"):
    return Job(
        title=title,
        url=url,
        company=company,
        location=location,
        source="test",
        description="Python and SQL. 0-2 years experience.",
        posted_at=date.today().isoformat(),
    )


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "jobs.db")
        self.settings = make_settings(self.tmp.name)
        self.feeds = [Feed("test", "http://feed")]

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def run_pipeline(self, jobs, ollama=None, notion=None):
        pipeline = Pipeline(
            self.settings,
            self.db,
            self.feeds,
            ollama=ollama or FakeOllama(),
            notion=notion or FakeNotion(),
            fetcher=lambda feed: (list(jobs), None),
        )
        return pipeline, pipeline.run()

    def test_dedupe_filter_score_and_sync(self):
        jobs = [
            make_job("Junior Backend Engineer", "https://a.example/1"),
            # Same company/title/location, mirrored URL -> duplicate.
            make_job("Junior Backend Engineer", "https://b.example/2"),
            make_job("Senior Backend Engineer", "https://a.example/3"),
        ]
        notion = FakeNotion()
        _, stats = self.run_pipeline(jobs, notion=notion)

        self.assertEqual(stats.fetched, 3)
        self.assertEqual(stats.new, 2)
        self.assertEqual(stats.duplicates, 1)
        self.assertEqual(stats.rejected, 1)
        self.assertEqual(stats.scored, 1)
        self.assertEqual(stats.synced, 1)
        self.assertEqual(len(notion.pages), 1)
        self.assertEqual(self.db.counts(), {"synced": 1, "rejected": 1})

    def test_low_score_is_rejected_but_scored(self):
        notion = FakeNotion()
        _, stats = self.run_pipeline(
            [make_job("Junior Backend Engineer", "https://a.example/1")],
            ollama=FakeOllama(score=10),
            notion=notion,
        )
        self.assertEqual(stats.rejected, 1)
        self.assertEqual(stats.synced, 0)
        self.assertEqual(notion.pages, [])
        row = self.db.list_jobs()[0]
        self.assertEqual(row["ai_score"], 10)
        self.assertEqual(row["status"], "rejected")

    def test_sync_failure_then_recovery(self):
        notion = FakeNotion(fail=True)
        pipeline, stats = self.run_pipeline(
            [make_job("Junior Backend Engineer", "https://a.example/1")],
            notion=notion,
        )
        self.assertEqual(stats.sync_failed, 1)
        self.assertEqual(self.db.counts(), {"sync_failed": 1})

        # Make the retry immediately due, then heal Notion.
        with self.db._write() as conn:
            conn.execute(
                "UPDATE jobs SET next_retry_at = '2000-01-01T00:00:00+00:00'"
            )
        notion.fail = False
        recovered = pipeline.retry_pending()
        self.assertEqual(recovered.synced, 1)
        self.assertEqual(self.db.counts(), {"synced": 1})

    def test_ai_failure_then_retry(self):
        failing = FakeOllama(fail=True)
        notion = FakeNotion()
        pipeline, stats = self.run_pipeline(
            [make_job("Junior Backend Engineer", "https://a.example/1")],
            ollama=failing,
            notion=notion,
        )
        self.assertEqual(stats.ai_unavailable, 1)
        self.assertEqual(self.db.counts(), {"ai_failed": 1})

        pipeline.ollama = FakeOllama()
        recovered = pipeline.retry_pending()
        self.assertEqual(recovered.synced, 1)
        self.assertEqual(self.db.counts(), {"synced": 1})

    def test_ai_failure_recovered_automatically_on_next_run(self):
        pipeline, first = self.run_pipeline(
            [make_job("Junior Backend Engineer", "https://a.example/1")],
            ollama=FakeOllama(fail=True),
            notion=FakeNotion(),
        )
        self.assertEqual(first.ai_unavailable, 1)
        self.assertEqual(self.db.counts(), {"ai_failed": 1})

        pipeline.ollama = FakeOllama()
        pipeline.fetcher = lambda feed: ([], None)
        second = pipeline.run()
        self.assertEqual(second.synced, 1)
        self.assertEqual(self.db.counts(), {"synced": 1})

    def test_dry_run_never_writes_to_notion(self):
        self.settings.dry_run = True
        notion = FakeNotion()
        _, stats = self.run_pipeline(
            [make_job("Junior Backend Engineer", "https://a.example/1")],
            notion=notion,
        )
        self.assertEqual(stats.synced, 0)
        self.assertEqual(notion.calls, [])
        self.assertEqual(self.db.counts(), {"scored": 1})

    def test_no_ollama_leaves_job_pending(self):
        pipeline = Pipeline(
            self.settings,
            self.db,
            self.feeds,
            ollama=None,
            notion=FakeNotion(),
            fetcher=lambda feed: (
                [make_job("Junior Backend Engineer", "https://a.example/1")],
                None,
            ),
        )
        stats = pipeline.run()
        self.assertEqual(stats.ai_unavailable, 1)
        self.assertEqual(self.db.counts(), {"new": 1})

    def test_max_jobs_per_run_caps_processing(self):
        self.settings.max_jobs_per_run = 2
        jobs = [
            make_job(f"Junior Engineer {i}", f"https://a.example/{i}")
            for i in range(5)
        ]
        _, stats = self.run_pipeline(jobs)
        self.assertEqual(stats.fetched, 5)
        self.assertLessEqual(stats.new, 2)

    def test_budget_is_shared_across_feeds(self):
        self.settings.max_jobs_per_run = 2
        self.feeds = [Feed("a", "http://a"), Feed("b", "http://b")]

        def fetcher(feed):
            if feed.name == "a":
                return [make_job("Junior Engineer A", "https://a.example/1")], None
            return [make_job("Junior Engineer B", "https://b.example/1")], None

        pipeline = Pipeline(
            self.settings, self.db, self.feeds, ollama=FakeOllama(),
            notion=FakeNotion(), fetcher=fetcher,
        )
        stats = pipeline.run()
        self.assertEqual(stats.new, 2)
        titles = {row["title"] for row in self.db.list_jobs()}
        self.assertEqual(titles, {"Junior Engineer A", "Junior Engineer B"})

    def test_second_run_marks_everything_duplicate(self):
        jobs = [make_job("Junior Backend Engineer", "https://a.example/1")]
        self.run_pipeline(jobs)
        _, stats = self.run_pipeline(jobs)
        self.assertEqual(stats.new, 0)
        self.assertEqual(stats.duplicates, 1)

    def test_resume_profile_is_derived_and_cached(self):
        self.settings.resume_text = "Jane Doe\nRust systems engineer, 3 years."
        self.settings.profile_mode = "resume"
        ollama = FakeOllama(
            derived={
                "skills": ["rust", "linux"],
                "target_roles": ["systems engineer"],
                "years_experience": 3,
                "seniority": "mid",
                "locations": ["Remote"],
            }
        )
        pipeline, stats = self.run_pipeline(
            [make_job("Junior Backend Engineer", "https://a.example/1")],
            ollama=ollama,
        )
        self.assertEqual(stats.errors, [])
        self.assertEqual(ollama.extract_calls, 1)
        self.assertEqual(ollama.last_profile["skills"], ["rust", "linux"])
        self.assertEqual(ollama.last_profile["target_roles"], ["systems engineer"])
        self.assertEqual(ollama.last_profile["years_experience"], 3)
        self.assertEqual(ollama.last_profile["seniority"], "mid")

        # A second run reuses the cached profile; no extra model call.
        pipeline.fetcher = lambda feed: ([], None)
        pipeline.run()
        self.assertEqual(ollama.extract_calls, 1)

    def test_merge_mode_combines_resume_and_env(self):
        self.settings.resume_text = "Jane Doe\nRust systems engineer."
        self.settings.profile_mode = "merge"
        ollama = FakeOllama(
            derived={
                "skills": ["rust"],
                "target_roles": ["systems engineer"],
                "years_experience": 3,
                "seniority": "mid",
                "locations": [],
            }
        )
        pipeline, _ = self.run_pipeline(
            [make_job("Junior Backend Engineer", "https://a.example/1")],
            ollama=ollama,
        )
        self.assertIn("rust", ollama.last_profile["skills"])
        self.assertIn("python", ollama.last_profile["skills"])
        self.assertIn("systems engineer", ollama.last_profile["target_roles"])
        self.assertIn("software engineer", ollama.last_profile["target_roles"])

    def test_profile_extraction_failure_falls_back_to_env(self):
        self.settings.resume_text = "Jane Doe\nRust engineer."
        self.settings.profile_mode = "resume"
        ollama = FakeOllama(fail=True)
        pipeline, stats = self.run_pipeline(
            [make_job("Junior Backend Engineer", "https://a.example/1")],
            ollama=ollama,
        )
        self.assertTrue(any("profile extraction" in e for e in stats.errors))
        # Scoring also fails because FakeOllama.fail=True, but the profile
        # fallback itself must not crash the run.
        self.assertIsNotNone(pipeline.profile)
        self.assertEqual(pipeline.profile["skills"], self.settings.user_skills)


if __name__ == "__main__":
    unittest.main()
