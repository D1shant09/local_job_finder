import unittest

from jobfinder.models import AIResult, Job
from jobfinder.notion_sync import (
    NotionSchemaError,
    ResolvedSchema,
    build_properties,
)

SCHEMA = ResolvedSchema(
    data_source_id="ds-1",
    database_id="db-1",
    title="Jobs",
    properties={
        "Company": {"type": "rich_text"},
        "Skills Matched": {"type": "rich_text"},
        "AI Summary": {"type": "rich_text"},
        "Source": {"type": "rich_text"},
        "Data Found": {"type": "date", "date": {}},
        "Job Type": {"type": "select", "select": {"options": []}},
        "Skills Missing": {"type": "rich_text"},
        "Apply URL": {"type": "url"},
        "Location": {"type": "select", "select": {"options": []}},
        "Experience": {"type": "rich_text"},
        "Status ": {
            "type": "status",
            "status": {
                "options": [
                    {"name": "Not started"},
                    {"name": "In progress"},
                    {"name": "Done"},
                ]
            },
        },
        "Match Score": {"type": "number", "number": {"format": "number"}},
        "Job Title": {"type": "title", "title": {}},
    },
)

JOB = Job(
    title="  Junior Backend Engineer  ",
    url="https://example.com/jobs/1",
    company="Acme",
    location="Remote",
    source="Remotive",
    description="Python",
    posted_at="2026-12-06",
)
AI = AIResult(
    score=87,
    eligible=True,
    summary="Good fit.",
    skills_matched=["python", "sql"],
    skills_missing=["docker"],
    job_type="Full-time",
    experience="0-2 years",
)


class NotionPayloadTests(unittest.TestCase):
    def test_exact_property_names_and_types(self):
        payload = build_properties(SCHEMA, JOB, AI, status="Not started")

        self.assertEqual(
            payload["Job Title"],
            {"title": [{"type": "text", "text": {"content": "Junior Backend Engineer"}}]},
        )
        self.assertEqual(payload["Apply URL"], {"url": "https://example.com/jobs/1"})
        self.assertEqual(payload["Data Found"], {"date": {"start": "2026-12-06"}})
        self.assertEqual(payload["Job Type"], {"select": {"name": "Full-time"}})
        self.assertEqual(payload["Location"], {"select": {"name": "Remote"}})
        self.assertEqual(payload["Match Score"], {"number": 87})
        # The real database's property is literally "Status " (trailing space).
        self.assertEqual(payload["Status "], {"status": {"name": "Not started"}})
        self.assertEqual(
            payload["Company"],
            {"rich_text": [{"type": "text", "text": {"content": "Acme"}}]},
        )

    def test_long_text_is_chunked_below_notion_limit(self):
        ai = AIResult(score=50, summary="x" * 5000)
        payload = build_properties(SCHEMA, JOB, ai)
        chunks = payload["AI Summary"]["rich_text"]
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk["text"]["content"]), 1900)

    def test_invalid_url_becomes_null(self):
        job = Job(title="T", url="javascript:alert(1)", posted_at="2026-12-06")
        payload = build_properties(SCHEMA, job, AI)
        self.assertEqual(payload["Apply URL"], {"url": None})

    def test_unknown_status_falls_back_to_valid_option(self):
        payload = build_properties(SCHEMA, JOB, AI, status="Bogus")
        self.assertEqual(payload["Status "], {"status": {"name": "Not started"}})

    def test_empty_title_uses_placeholder(self):
        payload = build_properties(SCHEMA, Job(title="", url="https://e.com"), AI)
        self.assertEqual(
            payload["Job Title"]["title"][0]["text"]["content"], "Untitled"
        )

    def test_multi_select_schema_is_split(self):
        schema = ResolvedSchema(
            "ds", "db", "Jobs",
            {
                "Job Title": {"type": "title"},
                "Skills Matched": {"type": "multi_select"},
            },
        )
        payload = build_properties(schema, JOB, AI)
        self.assertEqual(
            payload["Skills Matched"],
            {"multi_select": [{"name": "python"}, {"name": "sql"}]},
        )

    def test_status_property_without_options_is_omitted(self):
        schema = ResolvedSchema(
            "ds", "db", "Jobs",
            {
                "Job Title": {"type": "title"},
                "Status": {"type": "status", "status": {"options": []}},
            },
        )
        payload = build_properties(schema, JOB, AI)
        self.assertNotIn("Status", payload)

    def test_missing_title_property_raises(self):
        schema = ResolvedSchema("ds", "db", "Jobs", {"Company": {"type": "rich_text"}})
        with self.assertRaises(NotionSchemaError):
            build_properties(schema, JOB, AI)

    def test_find_normalizes_names(self):
        self.assertIsNotNone(SCHEMA.find("status"))
        self.assertIsNotNone(SCHEMA.find("date"))
        self.assertEqual(SCHEMA.find("status")[0], "Status ")


if __name__ == "__main__":
    unittest.main()
