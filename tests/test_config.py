import os
import unittest
from pathlib import Path
from unittest.mock import patch

from jobfinder.config import PROJECT_ROOT, Settings


class ConfigTests(unittest.TestCase):
    def test_relative_paths_resolve_against_project_root(self):
        env = {
            "NOTION_TOKEN": "ntn_test",
            "NOTION_DATABASE_ID": "a" * 32,
            "DB_PATH": "data/jobs.db",
            "FEEDS_FILE": "config/feeds.json",
            "SCHEDULE_TIMEZONE": "Asia/Kolkata",
            "SCHEDULE_CRON": "0 9 * * *",
        }
        with patch.dict(os.environ, env, clear=False):
            settings = Settings.from_env()
        self.assertEqual(settings.db_path, PROJECT_ROOT / "data" / "jobs.db")
        self.assertEqual(settings.feeds_file, PROJECT_ROOT / "config" / "feeds.json")
        self.assertEqual(settings.validate(), [])

    def test_validate_reports_bad_values(self):
        settings = Settings(
            notion_token="",
            notion_database_id="not-a-notion-id",
            timezone="Mars/Olympus_Mons",
            schedule_cron="not a cron",
            feeds_file=Path("/definitely/missing/feeds.json"),
        )
        errors = " | ".join(settings.validate())
        self.assertIn("NOTION_TOKEN", errors)
        self.assertIn("NOTION_DATABASE_ID", errors)
        self.assertIn("timezone", errors.lower())
        self.assertIn("SCHEDULE_CRON", errors)
        self.assertIn("Feeds file", errors)

    def test_redaction_never_leaks_token(self):
        settings = Settings(notion_token="ntn_1234567890abcdef", notion_database_id="a" * 32)
        dumped = str(settings.redacted())
        self.assertNotIn("1234567890abcdef", dumped)
        self.assertIn("ntn_", dumped)


if __name__ == "__main__":
    unittest.main()
