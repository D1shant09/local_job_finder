import os
import tempfile
import unittest
from datetime import date, timedelta

from jobfinder.config import Settings
from jobfinder.connectors import SourceConfig
from jobfinder.db import SCHEMA_VERSION, Database
from jobfinder.models import AIResult, Job
from jobfinder.pipeline import Pipeline
from jobfinder.sources import Feed


class CountingOllama:
    def __init__(self, score: int = 86):
        self.score = score
        self.score_calls: list[int | None] = []

    def score_job(self, job: Job, profile: dict) -> AIResult:
        self.score_calls.append(job.id)
        return AIResult(
            score=self.score,
            eligible=True,
            summary="Strong junior backend fit.",
            skills_matched=["python", "sql"],
            skills_missing=[],
            job_type="Full-time",
            experience="0-2 years",
        )


class CountingNotion:
    def __init__(self):
        self.synced_titles: list[str] = []

    def sync(self, job: Job, ai: AIResult, default_status: str = "New") -> str:
        self.synced_titles.append(job.title)
        return f"page-{len(self.synced_titles)}"


def make_settings(db_path: str, **overrides) -> Settings:
    base = dict(
        notion_token="ntn_test",
        notion_database_id="0" * 32,
        db_path=db_path,
        resume_path=None,
        resume_text="",
        profile_mode="env",
        allowed_locations=["remote", "india", "bengaluru"],
        strict_location=False,
        min_match_score=65,
        max_age_days=30,
        max_jobs_per_run=50,
        ollama_embed_model="",
        dry_run=False,
    )
    base.update(overrides)
    return Settings(**base)


class DeduplicationEdgeCaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.db = Database(self.db_path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_identical_jobs_from_different_feeds_preserve_all_sources(self):
        j1 = Job(
            title="Junior Python Developer",
            url="https://careers.acme.test/jobs/python-dev?utm_source=wwr",
            company="Acme",
            location="Remote",
            source="WeWorkRemotely",
            description="Build Python and SQL APIs. 0-2 years experience.",
            raw={"source_type": "rss", "application_url": "https://careers.acme.test/apply/1"},
        )
        j2 = Job(
            title="Junior Python Developer",
            url="https://jobicy.com/listing/acme-python-dev?utm_source=jobicy",
            company="Acme",
            location="Remote",
            source="Jobicy",
            description="Build Python and SQL APIs. 0-2 years experience.",
            raw={"source_type": "rss", "application_url": "https://careers.acme.test/apply/1"},
        )

        res1 = self.db.upsert_job(j1)
        res2 = self.db.upsert_job(j2)

        self.assertTrue(res1.is_new)
        self.assertEqual(res1.outcome, "inserted")
        self.assertFalse(res2.is_new)
        self.assertEqual(res1.job_id, res2.job_id)

        sources = self.db.get_job_sources(res1.job_id)
        self.assertEqual({row["source"] for row in sources}, {"WeWorkRemotely", "Jobicy"})
        stored = self.db.get_job(res1.job_id)
        self.assertEqual(stored.source, "WeWorkRemotely")
        self.assertEqual(stored.application_url, "https://careers.acme.test/apply/1")

    def test_different_vacancies_with_identical_titles_and_blank_company_never_merge(self):
        # Blank company from two different aggregator URLs with identical titles
        a = Job(
            title="Software Engineer",
            url="https://feed-a.example/jobs/101",
            company="",
            location="Remote",
            source="Feed A",
            description="Work on payments backend.",
        )
        b = Job(
            title="Software Engineer",
            url="https://feed-b.example/jobs/202",
            company="",
            location="Remote",
            source="Feed B",
            description="Work on mobile Android SDK.",
        )
        res_a = self.db.upsert_job(a)
        res_b = self.db.upsert_job(b)

        self.assertTrue(res_a.is_new)
        self.assertTrue(res_b.is_new)
        self.assertNotEqual(res_a.job_id, res_b.job_id)

    def test_same_vacancy_with_tracking_and_ats_url_variants_dedupes(self):
        # First seen via Ashby URL with tracking param
        j1 = Job(
            title="Backend Engineer",
            url="https://jobs.ashbyhq.com/acme/req-777?ashby_jid=999&utm_source=linkedin",
            company="Acme",
            location="Bengaluru, India",
            source="Ashby: Acme",
            external_id="req-777",
            raw={"source_type": "ashby", "application_url": "https://jobs.ashbyhq.com/acme/req-777/application"},
        )
        # Re-seen via aggregator pointing to applicationUrl or tracking redirect
        j2 = Job(
            title="Backend Engineer (India)",
            url="https://jobs.ashbyhq.com/acme/req-777/application?gh_jid=111",
            company="Acme",
            location="Bengaluru",
            source="Himalayas",
            raw={"source_type": "rss", "application_url": "https://jobs.ashbyhq.com/acme/req-777/application"},
        )
        r1 = self.db.upsert_job(j1)
        r2 = self.db.upsert_job(j2)
        self.assertTrue(r1.is_new)
        self.assertFalse(r2.is_new)
        self.assertEqual(r1.job_id, r2.job_id)

    def test_jobs_with_missing_locations_and_descriptions_preserved_and_disambiguated(self):
        no_loc = Job(
            title="Python Intern",
            url="https://board.example/1",
            company="StartupA",
            location="",
            source="RSS A",
            description="",
        )
        no_desc_other_url = Job(
            title="Python Intern",
            url="https://board.example/2",
            company="",
            location="",
            source="RSS B",
            description="",
        )
        r1 = self.db.upsert_job(no_loc)
        r2 = self.db.upsert_job(no_desc_other_url)
        self.assertTrue(r1.is_new)
        self.assertTrue(r2.is_new)
        self.assertNotEqual(r1.job_id, r2.job_id)
        # Missing descriptions must not generate noisy probable_duplicate flags
        self.assertIsNone(r2.probable_duplicate_of)

    def test_cross_ats_duplicates_and_distinct_company_external_id_isolation(self):
        desc = (
            "Join our core backend engineering team writing Python microservices with "
            "FastAPI, PostgreSQL, Redis, Docker, and Kubernetes in Bengaluru."
        )
        gh = Job(
            title="Backend Engineer",
            url="https://boards.greenhouse.io/acme/jobs/42",
            company="Acme",
            location="Bengaluru, India",
            source="GH: Acme",
            external_id="42",
            description=desc,
            raw={"source_type": "greenhouse"},
        )
        # Same role reposted on SmartRecruiters with slight location wording -> flagged as probable duplicate
        sr = Job(
            title="Backend Engineer (Python)",
            url="https://jobs.smartrecruiters.com/Acme/sr-999",
            company="Acme",
            location="Remote - India",
            source="SR: Acme",
            external_id="sr-999",
            description=desc,
            raw={"source_type": "smartrecruiters"},
        )
        # Different company sharing numeric external_id="42" -> isolated!
        other_co = Job(
            title="Backend Engineer",
            url="https://jobs.smartrecruiters.com/Beta/42",
            company="Beta",
            location="Bengaluru, India",
            source="SR: Beta",
            external_id="42",
            description=desc,
            raw={"source_type": "smartrecruiters"},
        )
        r_gh = self.db.upsert_job(gh)
        r_sr = self.db.upsert_job(sr)
        r_other = self.db.upsert_job(other_co)

        self.assertTrue(r_gh.is_new)
        self.assertTrue(r_sr.is_new)
        self.assertTrue(r_other.is_new)
        self.assertEqual(r_sr.probable_duplicate_of, r_gh.job_id)
        self.assertIsNone(r_other.probable_duplicate_of)


class LifecycleAndObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.db = Database(self.db_path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_expired_reopened_updated_description_and_no_duplicate_ai_scoring(self):
        settings = make_settings(self.db_path, max_age_days=30, max_jobs_per_run=0)
        ollama = CountingOllama(score=88)
        notion = CountingNotion()
        src = SourceConfig(name="GH: Acme", kind="greenhouse", identifier="acme")

        job_v1 = Job(
            title="Junior Python Developer",
            url="https://boards.greenhouse.io/acme/jobs/100",
            company="Acme",
            location="Remote",
            source="GH: Acme",
            external_id="100",
            posted_at=date.today().isoformat(),
            description="Initial backend role with Python and SQL for freshers." * 2,
            raw={"source_type": "greenhouse"},
        )

        # Run 1: initial ingestion scores & syncs once
        p1 = Pipeline(
            settings, self.db, [src], ollama=ollama, notion=notion,
            fetcher=lambda s: ([job_v1], None),
        )
        s1 = p1.run()
        self.assertEqual(s1.inserted, 1)
        self.assertEqual(s1.scored, 1)
        self.assertEqual(s1.synced, 1)
        self.assertEqual(len(ollama.score_calls), 1)

        # Run 2: job disappears from board -> marked inactive
        p2 = Pipeline(
            settings, self.db, [src], ollama=ollama, notion=notion,
            fetcher=lambda s: ([Job(title="Other Role", url="https://boards.greenhouse.io/acme/jobs/101", company="Acme", source="GH: Acme", external_id="101", location="Remote", posted_at=date.today().isoformat(), description="New DevOps role." * 2, raw={"source_type": "greenhouse"})], None),
        )
        s2 = p2.run()
        self.assertGreaterEqual(s2.closed_expired, 1)
        closed_job = self.db.get_job(1)
        self.assertFalse(closed_job.is_active)

        # Run 3: job_v1 reopens with UNCHANGED description -> reopened=1, NO duplicate AI scoring!
        job_v1_reopened = Job(
            title="Junior Python Developer",
            url="https://boards.greenhouse.io/acme/jobs/100",
            company="Acme",
            location="Remote",
            source="GH: Acme",
            external_id="100",
            posted_at=date.today().isoformat(),
            description="Initial backend role with Python and SQL for freshers." * 2,
            raw={"source_type": "greenhouse"},
        )
        calls_before_reopen = len(ollama.score_calls)
        p3 = Pipeline(
            settings, self.db, [src], ollama=ollama, notion=notion,
            fetcher=lambda s: ([job_v1_reopened], None),
        )
        s3 = p3.run()
        self.assertEqual(s3.reopened, 1)
        self.assertEqual(s3.updated, 1)
        self.assertEqual(len(ollama.score_calls), calls_before_reopen)
        row = self.db.list_jobs(limit=10)[-1]
        self.assertEqual(row["is_active"], 1)
        self.assertIsNotNone(row["reopened_at"])
        self.assertIsNone(row["closed_at"])

        # Run 4: job_v1 description changes materially -> updated=1 and re-evaluated
        job_v1_changed = Job(
            title="Junior Python Developer",
            url="https://boards.greenhouse.io/acme/jobs/100",
            company="Acme",
            location="Remote",
            source="GH: Acme",
            external_id="100",
            posted_at=date.today().isoformat(),
            description="Completely rewritten JD requiring Rust, Go, Kafka, and distributed systems architecture." * 3,
            raw={"source_type": "greenhouse"},
        )
        calls_before_change = len(ollama.score_calls)
        p4 = Pipeline(
            settings, self.db, [src], ollama=ollama, notion=notion,
            fetcher=lambda s: ([job_v1_changed], None),
        )
        s4 = p4.run()
        self.assertEqual(s4.updated, 1)
        self.assertEqual(len(ollama.score_calls), calls_before_change + 1)
        self.assertIn("Rust, Go, Kafka", self.db.get_job(1).description)

        # Direct test of mark_expired on old posting dates
        stale = Job(
            title="Old Stale Role",
            url="https://example.com/old",
            company="OldCo",
            location="Remote",
            source="RSS Old",
            posted_at=(date.today() - timedelta(days=90)).isoformat(),
        )
        stale_res = self.db.upsert_job(stale)
        expired_count = self.db.mark_expired(max_age_days=30)
        self.assertGreaterEqual(expired_count, 1)
        self.assertFalse(self.db.get_job(stale_res.job_id).is_active)

        # Re-ingesting that already-expired stale job must NOT reopen or re-reject it
        rss_feed = Feed("RSS Old", "https://example.com/rss")
        p_stale = Pipeline(
            settings, self.db, [rss_feed], ollama=ollama, notion=notion,
            fetcher=lambda f: ([stale], None),
        )
        s_stale = p_stale.run()
        self.assertEqual(s_stale.reopened, 0)
        self.assertEqual(s_stale.closed_expired, 0)
        self.assertEqual(s_stale.rejected, 0)
        self.assertFalse(self.db.get_job(stale_res.job_id).is_active)

    def test_water_filling_budget_eliminates_silent_truncation_and_tracks_per_source_stats(self):
        # Reproduce the exact user symptom shape: Feed A has 20 jobs, Feed B has 5, Budget=25 -> 0 dropped!
        # Then test Budget=10 with Feed A=8 and Feed B=4 -> Feed B gets 4, Feed A gets remaining 6 (no waste!)
        settings = make_settings(self.db_path, max_jobs_per_run=10)
        feeds = [Feed("BigFeed", "http://big"), Feed("SmallFeed", "http://small")]

        big_jobs = [
            Job(
                title=f"Junior Engineer {i}",
                url=f"https://big.example/{i}",
                company=f"BigCo{i}",
                location="Remote",
                source="BigFeed",
                posted_at=date.today().isoformat(),
                description="Python SQL.",
            )
            for i in range(8)
        ]
        small_jobs = [
            Job(
                title=f"Junior Analyst {i}",
                url=f"https://small.example/{i}",
                company=f"SmallCo{i}",
                location="Remote",
                source="SmallFeed",
                posted_at=date.today().isoformat(),
                description="Python SQL.",
            )
            for i in range(4)
        ]

        def fetcher(feed):
            return (big_jobs if feed.name == "BigFeed" else small_jobs), None

        pipeline = Pipeline(
            settings, self.db, feeds, ollama=CountingOllama(), notion=CountingNotion(), fetcher=fetcher
        )
        stats = pipeline.run()
        d = stats.as_dict()

        self.assertEqual(d["fetched"], 12)
        self.assertEqual(d["parsed"], 12)
        self.assertEqual(d["inserted"], 10)
        self.assertEqual(d["skipped"], 2)
        self.assertEqual(d["skipped_reasons"].get("budget_cap"), 2)
        self.assertEqual(d["eligible_for_ai"], 10)

        # Verify per-source breakdown persisted in runs table
        big_src = d["per_source"]["BigFeed"]
        small_src = d["per_source"]["SmallFeed"]
        self.assertEqual(big_src["fetched"], 8)
        self.assertEqual(big_src["inserted"], 6)
        self.assertEqual(big_src["skipped"], 2)
        self.assertEqual(big_src["skipped_reasons"], {"budget_cap": 2})
        self.assertEqual(small_src["fetched"], 4)
        self.assertEqual(small_src["inserted"], 4)
        self.assertEqual(small_src["skipped"], 0)

        run_row = self.db.last_runs(1)[0]
        self.assertEqual(run_row["inserted"], 10)
        self.assertEqual(run_row["skipped"], 2)
        self.assertIn("BigFeed", run_row["per_source_json"])
        self.assertEqual(self.db.conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)


if __name__ == "__main__":
    unittest.main()
