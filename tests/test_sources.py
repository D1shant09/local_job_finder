import json
import os
import tempfile
import unittest

from jobfinder.sources import Feed, load_feeds, parse_feed_bytes, parse_feed_with_stats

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

    def test_extracts_himalayas_and_job_listing_namespaces_with_stats(self):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:himalayasJobs="https://himalayas.app/jobs/rss"
     xmlns:job_listing="https://jobicy.com/rss">
  <channel>
    <title>Aggregated Jobs</title>
    <item>
      <title>Backend Python Engineer</title>
      <link>https://himalayas.app/companies/nimbus/jobs/backend-1?utm_source=feed</link>
      <description><![CDATA[<p>Build FastAPI services in Python.</p>]]></description>
      <himalayasJobs:companyName>Nimbus AI</himalayasJobs:companyName>
      <himalayasJobs:locationRestriction>India</himalayasJobs:locationRestriction>
      <guid>him-1</guid>
    </item>
    <item>
      <title>Platform Developer</title>
      <link>https://jobicy.com/jobs/plat-2</link>
      <description><![CDATA[<p>Go and Kubernetes services.</p>]]></description>
      <job_listing:company>Orbit Tech</job_listing:company>
      <job_listing:location>Bengaluru, India</job_listing:location>
      <guid>jobicy-2</guid>
    </item>
    <item>
      <title></title>
      <link>https://example.com/missing-title</link>
    </item>
  </channel>
</rss>
"""
        jobs, err, fstats = parse_feed_with_stats(xml, Feed("Himalayas + Jobicy", "https://example.com/rss"))
        self.assertIsNone(err)
        self.assertEqual(len(jobs), 2)
        self.assertEqual(fstats.raw_count, 3)
        self.assertEqual(fstats.parsed_count, 2)
        self.assertEqual(fstats.skipped_reasons.get("missing_title_or_url"), 1)
        self.assertEqual(jobs[0].company, "Nimbus AI")
        self.assertEqual(jobs[0].location, "India")
        self.assertEqual(jobs[1].company, "Orbit Tech")
        self.assertEqual(jobs[1].location, "Bengaluru, India")


if __name__ == "__main__":
    unittest.main()
