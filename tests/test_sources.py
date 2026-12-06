import json
import os
import tempfile
import unittest

from jobfinder.sources import Feed, load_feeds, parse_feed_bytes

FEED_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Test Jobs</title>
    <item>
      <title>Acme Corp: Junior Python Developer (Remote)</title>
      <link>https://example.com/jobs/1?utm_source=rss&amp;utm_medium=feed</link>
      <description><![CDATA[<p>Python and SQL. 0-2 years experience.</p>]]></description>
      <pubDate>Sat, 05 Dec 2026 15:00:35 GMT</pubDate>
      <guid>job-1</guid>
      <category>Full-Time</category>
    </item>
    <item>
      <title>No Link Job</title>
      <description>should be skipped</description>
    </item>
  </channel>
</rss>
"""

EMPTY_XML = """<?xml version="1.0"?><rss version="2.0"><channel><title>x</title></channel></rss>"""


class SourceTests(unittest.TestCase):
    def test_parse_feed(self):
        jobs, error = parse_feed_bytes(FEED_XML, Feed("Test", "http://feed"))
        self.assertIsNone(error)
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job.company, "Acme Corp")
        self.assertEqual(job.title, "Junior Python Developer (Remote)")
        self.assertEqual(job.location, "Remote")
        self.assertEqual(job.job_type, "Full-Time")
        self.assertEqual(job.posted_at, "2026-12-05")
        self.assertEqual(job.url, "https://example.com/jobs/1")
        self.assertNotIn("utm_source", job.url)
        self.assertTrue(job.fingerprint)

    def test_empty_feed_reports_error(self):
        jobs, error = parse_feed_bytes(EMPTY_XML, Feed("Empty", "http://feed"))
        self.assertEqual(jobs, [])
        self.assertIsNotNone(error)
        self.assertIn("no entries", error.error)

    def test_load_feeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "feeds.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "feeds": [
                            {"name": "A", "url": "http://a", "enabled": True},
                            {"name": "B", "url": "http://b", "enabled": False},
                        ]
                    },
                    fh,
                )
            feeds = load_feeds(path)
            self.assertEqual([f.name for f in feeds], ["A"])


if __name__ == "__main__":
    unittest.main()
