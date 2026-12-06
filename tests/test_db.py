import os
import tempfile
import unittest

from jobfinder.db import Database
from jobfinder.models import AIResult, Job


def make_job(**overrides):
    base = dict(
        title="Backend Engineer",
        url="https://example.com/1",
        company="Acme",
        location="Remote",
        source="test",
        description="Python role",
        posted_at="2026-12-01",
    )
    base.update(overrides)
    return Job(**base)


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "test.db")
        self.db = Database(self.path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_insert_and_duplicate_by_fingerprint(self):
        job_id, new = self.db.add_job(make_job())
        self.assertTrue(new)
        # Same company/title/location, different URL => duplicate.
        other_id, new2 = self.db.add_job(make_job(url="https://mirror.example/99"))
        self.assertFalse(new2)
        self.assertEqual(job_id, other_id)
        self.assertEqual(self.db.counts(), {"new": 1})

    def test_duplicate_by_url(self):
        job_id, _ = self.db.add_job(make_job())
        other_id, new = self.db.add_job(
            make_job(title="Different Title", url="https://example.com/1")
        )
        self.assertFalse(new)
        self.assertEqual(job_id, other_id)

    def test_duplicate_fills_missing_fields(self):
        self.db.add_job(make_job(company="", location=""))
        self.db.add_job(make_job(company="Acme", location="Remote"))
        row = self.db.list_jobs()[0]
        self.assertEqual(row["company"], "Acme")
        self.assertEqual(row["location"], "Remote")

    def test_evaluation_and_sync_lifecycle(self):
        job_id, _ = self.db.add_job(make_job())
        ai = AIResult(score=88, eligible=True, summary="good", skills_matched=["python"])
        self.db.set_evaluation(job_id, ai, status="scored")
        self.assertEqual(self.db.get_ai_result(job_id).score, 88)

        pending = self.db.pending_sync()
        self.assertEqual([j.id for j in pending], [job_id])

        self.db.mark_synced(job_id, "page-1")
        self.assertEqual(self.db.pending_sync(), [])
        self.assertEqual(self.db.counts(), {"synced": 1})

    def test_failed_sync_backoff_and_recovery(self):
        job_id, _ = self.db.add_job(make_job())
        self.db.set_evaluation(job_id, AIResult(score=90, eligible=True), status="scored")

        will_retry = self.db.mark_sync_failed(job_id, "boom")
        self.assertTrue(will_retry)
        # Scheduled for the future, so it is not due yet.
        self.assertEqual(self.db.pending_sync(), [])
        row = self.db.list_jobs()[0]
        self.assertEqual(row["status"], "sync_failed")
        self.assertEqual(row["sync_attempts"], 1)
        self.assertIsNotNone(row["next_retry_at"])

        # Simulate time passing.
        with self.db._write() as conn:
            conn.execute(
                "UPDATE jobs SET next_retry_at = '2000-01-01T00:00:00+00:00' WHERE id = ?",
                (job_id,),
            )
        due = self.db.pending_sync()
        self.assertEqual([j.id for j in due], [job_id])

    def test_rejected_job_not_pending_sync(self):
        job_id, _ = self.db.add_job(make_job())
        self.db.mark_rejected(job_id, "too senior")
        self.assertEqual(self.db.pending_sync(), [])
        self.assertEqual(self.db.counts(), {"rejected": 1})

    def test_persistence_survives_reopen(self):
        job_id, _ = self.db.add_job(make_job())
        self.db.close()
        self.db = Database(self.path)
        self.assertIsNotNone(self.db.get_job(job_id))
        self.assertEqual(self.db.counts(), {"new": 1})

    def test_runs_are_recorded(self):
        run_id = self.db.start_run()
        self.db.finish_run(run_id, {"fetched": 3, "new": 1, "errors": ["e"]})
        run = self.db.last_runs()[0]
        self.assertEqual(run["fetched"], 3)
        self.assertEqual(run["status"], "ok")
        self.assertIn("e", run["error"])

    def test_parameterized_input_is_not_executed(self):
        evil = "'; DROP TABLE jobs; --"
        job_id, _ = self.db.add_job(make_job(title=evil, company=evil))
        self.assertIsNotNone(self.db.get_job(job_id))
        self.assertEqual(self.db.counts(), {"new": 1})


if __name__ == "__main__":
    unittest.main()
