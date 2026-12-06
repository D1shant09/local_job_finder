import os
import sqlite3
import tempfile
import unittest

from jobfinder.db import SCHEMA_VERSION, Database
from jobfinder.models import Job
from jobfinder.normalize import (
    extract_country,
    extract_experience_level,
    extract_salary,
    extract_skills,
    extract_work_mode,
    normalize_job,
)


class UnifiedNormalizationTests(unittest.TestCase):
    def test_normalize_job_populates_all_unified_fields(self):
        job = Job(
            title="Junior Python Backend Developer (Hybrid)",
            url="https://jobs.lever.co/acme/abc-1?utm_source=linkedin",
            company="Acme",
            location="Bengaluru, India",
            source="Lever: Acme",
            description=(
                "We are looking for a Junior Python Developer with 0-2 years of "
                "experience in Python, FastAPI, PostgreSQL, Docker, and Git. "
                "Compensation: ₹12,00,000 - ₹18,00,000 per year. Full-time hybrid role."
            ),
            posted_at="2026-12-01",
            external_id="abc-1",
            raw={
                "source_type": "lever",
                "original_url": "https://jobs.lever.co/acme/abc-1?utm_source=linkedin",
                "application_url": "https://jobs.lever.co/acme/abc-1/apply",
            },
        )
        normalize_job(job)
        self.assertTrue(job.job_id)
        self.assertEqual(job.source_type, "lever")
        self.assertEqual(job.url, "https://jobs.lever.co/acme/abc-1")
        self.assertEqual(
            job.original_url,
            "https://jobs.lever.co/acme/abc-1?utm_source=linkedin",
        )
        self.assertEqual(job.application_url, "https://jobs.lever.co/acme/abc-1/apply")
        self.assertEqual(job.country, "India")
        self.assertEqual(job.work_mode, "hybrid")
        self.assertEqual(job.employment_type, "Full-time")
        self.assertEqual(job.experience_level, "entry")
        self.assertIn("python", job.required_skills)
        self.assertIn("fastapi", job.required_skills)
        self.assertIn("postgresql", job.required_skills)
        self.assertEqual(job.salary_min, 1200000.0)
        self.assertEqual(job.salary_max, 1800000.0)
        self.assertEqual(job.currency, "INR")
        self.assertEqual(job.posted_date, "2026-12-01")
        self.assertTrue(job.is_active)

    def test_extractors_handle_variants(self):
        self.assertEqual(extract_work_mode("San Francisco, CA", explicit="OnSite"), "onsite")
        self.assertEqual(extract_work_mode("Remote - Worldwide"), "remote")
        self.assertEqual(extract_country("Hyderabad, India"), "India")
        self.assertEqual(extract_country("Austin, TX"), "United States")
        self.assertEqual(extract_country("Remote - Anywhere", work_mode="remote"), "Global")
        self.assertEqual(extract_experience_level("Software Engineer Intern", ""), "intern")
        self.assertEqual(extract_experience_level("Staff Platform Engineer", ""), "lead")
        self.assertEqual(
            extract_experience_level("Backend Developer", "Requires 4+ years experience."),
            "mid",
        )
        skills = extract_skills("Go & Kubernetes Engineer", "Experience with Golang, k8s, Postgres, and REST API.")
        self.assertEqual(set(skills), {"go", "kubernetes", "postgresql", "rest apis"})

        smin, smax, cur, _ = extract_salary("Salary: $100 - 130k USD")
        self.assertEqual((smin, smax, cur), (100000.0, 130000.0, "USD"))

        lpa_min, lpa_max, lpa_cur, _ = extract_salary("CTC: 8-12 LPA")
        self.assertEqual((lpa_min, lpa_max, lpa_cur), (800000.0, 1200000.0, "INR"))

        # Freehire-derived precision rules: Pan India is not remote, Indian SDE ladder, grade-blind MTS
        self.assertEqual(extract_work_mode("Anywhere in India"), "unknown")
        self.assertEqual(extract_country("Anywhere in India"), "India")
        self.assertEqual(extract_country("IN-KA-Bangalore"), "India")
        self.assertEqual(extract_experience_level("SDE-1 Backend", ""), "entry")
        self.assertEqual(extract_experience_level("Software Engineer II", ""), "mid")
        self.assertEqual(extract_experience_level("Graduate Engineer Trainee", ""), "entry")
        self.assertEqual(
            extract_experience_level("Member of Technical Staff - New Grad", ""),
            "entry",
        )
        ai_skills = extract_skills(
            "AI Backend Engineer",
            "Build RAG pipelines with LangChain, Hugging Face, Spring Boot, and Vector Databases.",
        )
        self.assertTrue({"rag", "langchain", "hugging face", "spring boot", "vector databases"}.issubset(set(ai_skills)))


class DedupeAndMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "test.db")
        self.db = Database(self.path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_dedupe_by_external_ats_id_and_company_isolation(self):
        j1 = Job(
            title="Backend Engineer",
            url="https://boards.greenhouse.io/acme/jobs/1001",
            company="Acme",
            location="Remote",
            source="GH: Acme",
            external_id="1001",
            raw={"source_type": "greenhouse"},
        )
        # Same ATS ID & company even if URL path changes -> duplicate
        j1_alias = Job(
            title="Backend Engineer",
            url="https://acme.com/careers/1001",
            company="Acme",
            location="Remote",
            source="GH: Acme",
            external_id="1001",
            raw={"source_type": "greenhouse"},
        )
        # Same numeric ATS ID at a DIFFERENT company -> NOT a duplicate
        other_company = Job(
            title="Backend Engineer",
            url="https://boards.greenhouse.io/beta/jobs/1001",
            company="Beta",
            location="Remote",
            source="GH: Beta",
            external_id="1001",
            raw={"source_type": "greenhouse"},
        )
        id1, new1 = self.db.add_job(j1)
        id2, new2 = self.db.add_job(j1_alias)
        id3, new3 = self.db.add_job(other_company)

        self.assertTrue(new1)
        self.assertFalse(new2)
        self.assertEqual(id1, id2)
        self.assertTrue(new3)
        self.assertNotEqual(id1, id3)

    def test_distinct_vacancies_with_same_title_and_company_are_not_merged(self):
        # Case A: Same title, company, location, different ATS external IDs
        v1 = Job(
            title="Software Engineer",
            url="https://boards.greenhouse.io/acme/jobs/501",
            company="Acme",
            location="Bengaluru, India",
            source="GH: Acme",
            description="Build core payments microservices using Python, FastAPI, PostgreSQL and Kafka." * 2,
            external_id="501",
            raw={"source_type": "greenhouse"},
        )
        v2 = Job(
            title="Software Engineer",
            url="https://boards.greenhouse.io/acme/jobs/502",
            company="Acme",
            location="Bengaluru, India",
            source="GH: Acme",
            description="Train computer vision models with PyTorch, CUDA, C++, and distributed GPU clusters." * 2,
            external_id="502",
            raw={"source_type": "greenhouse"},
        )
        id1, new1 = self.db.add_job(v1)
        id2, new2 = self.db.add_job(v2)
        self.assertTrue(new1)
        self.assertTrue(new2)
        self.assertNotEqual(id1, id2)

        # Case B: No external IDs, same title/company/location, clearly distinct descriptions
        r1 = Job(
            title="Data Analyst",
            url="https://board-a.example/da-1",
            company="Globex",
            location="Remote",
            source="RSS A",
            description=(
                "Marketing attribution analyst working on Google Analytics, campaign ROI dashboards, "
                "HubSpot CRM funnels, A/B email tests, and paid acquisition spend forecasting."
            ),
        )
        r2 = Job(
            title="Data Analyst",
            url="https://board-b.example/da-2",
            company="Globex",
            location="Remote",
            source="RSS B",
            description=(
                "Supply chain inventory analyst optimizing warehouse shipping routes, freight carrier SLAs, "
                "ERP procurement schedules, customs clearance bottlenecks, and factory lead times."
            ),
        )
        rid1, rnew1 = self.db.add_job(r1)
        rid2, rnew2 = self.db.add_job(r2)
        self.assertTrue(rnew1)
        self.assertTrue(rnew2)
        self.assertNotEqual(rid1, rid2)

    def test_similarity_candidate_detection_flags_cross_board_near_duplicates(self):
        desc = (
            "Join our backend team to build scalable REST APIs in Python and FastAPI "
            "backed by PostgreSQL and Docker on AWS. 0-2 years experience required."
        )
        j1 = Job(
            title="Junior Python Backend Developer",
            url="https://weworkremotely.com/jobs/1",
            company="Nimbus",
            location="Remote",
            source="WWR",
            description=desc,
        )
        # Slightly different title and location so fingerprint differs, but same role
        j2 = Job(
            title="Python Backend Developer (Junior)",
            url="https://remotive.com/jobs/99",
            company="Nimbus",
            location="Remote - India",
            source="Remotive",
            description=desc,
        )
        id1, new1 = self.db.add_job(j1)
        id2, new2 = self.db.add_job(j2)
        self.assertTrue(new1)
        self.assertTrue(new2)

        cands = self.db.get_duplicate_candidates(id2)
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["candidate_job_id"], id1)
        self.assertGreaterEqual(cands[0]["similarity"], 0.80)

    def test_migration_from_v1_preserves_existing_records_and_backfills(self):
        v1_path = os.path.join(self.tmp.name, "legacy_v1.db")
        conn = sqlite3.connect(v1_path)
        conn.executescript(
            """
            CREATE TABLE jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT NOT NULL,
                url TEXT NOT NULL,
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
                last_error TEXT
            );
            CREATE UNIQUE INDEX idx_jobs_fingerprint ON jobs(fingerprint);
            CREATE UNIQUE INDEX idx_jobs_url ON jobs(url);
            CREATE TABLE runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL DEFAULT 'running',
                fetched INTEGER NOT NULL DEFAULT 0,
                new INTEGER NOT NULL DEFAULT 0,
                duplicates INTEGER NOT NULL DEFAULT 0,
                rejected INTEGER NOT NULL DEFAULT 0,
                scored INTEGER NOT NULL DEFAULT 0,
                synced INTEGER NOT NULL DEFAULT 0,
                sync_failed INTEGER NOT NULL DEFAULT 0,
                ai_unavailable INTEGER NOT NULL DEFAULT 0,
                error TEXT
            );
            CREATE TABLE profile_cache (
                cache_key TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            PRAGMA user_version = 1;
            """
        )
        conn.execute(
            """
            INSERT INTO jobs (
                fingerprint, url, title, company, location, source, description,
                job_type, posted_at, first_seen, last_seen, status, ai_score,
                ai_eligible, ai_summary, notion_page_id
            ) VALUES (
                'legacy-fp-1', 'https://example.com/legacy/1', 'Junior Python Dev',
                'LegacyCo', 'Bengaluru, India', 'LegacyRSS',
                'Full-time Python and SQL role. Hybrid in Bengaluru.',
                'Full-time', '2026-12-01', '2026-12-01T00:00:00+00:00',
                '2026-12-01T00:00:00+00:00', 'synced', 85, 1, 'Great fit', 'page-99'
            )
            """
        )
        conn.commit()
        conn.close()

        migrated = Database(v1_path)
        try:
            ver = migrated.conn.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(ver, SCHEMA_VERSION)
            job = migrated.get_job(1)
            self.assertIsNotNone(job)
            self.assertEqual(job.title, "Junior Python Dev")
            self.assertEqual(job.notion_page_id, "page-99")
            self.assertEqual(job.status, "synced")
            self.assertTrue(job.job_id)
            self.assertEqual(job.country, "India")
            self.assertEqual(job.work_mode, "hybrid")
            self.assertEqual(job.experience_level, "entry")
            self.assertIn("python", job.required_skills)
            self.assertIn("sql", job.required_skills)
            self.assertEqual(migrated.get_ai_result(1).score, 85)
        finally:
            migrated.close()

    def test_mark_inactive_missing(self):
        self.db.add_job(
            Job(title="Role A", url="https://a.example/1", company="A", source="GH: A")
        )
        self.db.add_job(
            Job(title="Role B", url="https://a.example/2", company="A", source="GH: A")
        )
        deactivated = self.db.mark_inactive_missing("GH: A", {"https://a.example/1"})
        self.assertEqual(deactivated, 1)
        self.assertTrue(self.db.get_job(1).is_active)
        self.assertFalse(self.db.get_job(2).is_active)


if __name__ == "__main__":
    unittest.main()
