import unittest
from datetime import datetime
from types import SimpleNamespace

from jobfinder.scheduler import build_scheduler, describe_schedule, validate_timezone


class FakePipeline:
    def run(self):
        return SimpleNamespace(as_dict=lambda: {"ok": True})


def settings(**overrides):
    base = dict(
        timezone="Asia/Kolkata",
        schedule_cron="0 9 * * *",
        run_on_start=False,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class SchedulerTests(unittest.TestCase):
    def test_valid_timezone(self):
        tz = validate_timezone("Asia/Kolkata")
        self.assertEqual(str(tz), "Asia/Kolkata")

    def test_invalid_timezone_raises(self):
        with self.assertRaises(ValueError):
            validate_timezone("Mars/Olympus_Mons")

    def test_describe_schedule_has_next_fire(self):
        text = describe_schedule(settings())
        self.assertIn("Asia/Kolkata", text)
        self.assertIn("next=", text)

    def test_cron_trigger_uses_configured_timezone(self):
        scheduler = build_scheduler(settings(), FakePipeline(), blocking=False)
        job = scheduler.get_job("jobfinder-run")
        self.assertIsNotNone(job)
        self.assertEqual(job.max_instances, 1)
        self.assertTrue(job.coalesce)

        trigger = job.trigger
        now = datetime(2026, 12, 6, 8, 0, tzinfo=validate_timezone("Asia/Kolkata"))
        nxt = trigger.get_next_fire_time(None, now)
        self.assertEqual((nxt.hour, nxt.minute), (9, 0))
        self.assertEqual(nxt.date(), now.date())

    def test_run_on_start_adds_startup_job(self):
        scheduler = build_scheduler(
            settings(run_on_start=True), FakePipeline(), blocking=False
        )
        self.assertIsNotNone(scheduler.get_job("jobfinder-startup"))


if __name__ == "__main__":
    unittest.main()
