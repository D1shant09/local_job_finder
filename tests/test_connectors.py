import json
import os
import tempfile
import unittest
from datetime import date, timedelta

import requests

from jobfinder.connectors import (
    AshbyConnector,
    GreenhouseConnector,
    LeverConnector,
    RSSConnector,
    RecruiteeConnector,
    SmartRecruitersConnector,
    SourceConfig,
    TeamtailorConnector,
    WorkableConnector,
    WorkdayConnector,
    build_connector,
    fetch_source,
    fetch_source_with_stats,
    load_sources,
)


class FakeResponse:
    def __init__(self, status_code=200, payload=None, raw_bytes=None, headers=None):
        self.status_code = status_code
        self.headers = headers or {}
        if raw_bytes is not None:
            self._bytes = raw_bytes
        elif payload is not None:
            self._bytes = json.dumps(payload).encode("utf-8")
        else:
            self._bytes = b""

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
        for i in range(0, len(self._bytes), chunk_size):
            yield self._bytes[i : i + chunk_size]


class FakeSession:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        result = self.handler(method, url, **kwargs)
        if isinstance(result, Exception):
            raise result
        return result


class ConnectorTests(unittest.TestCase):
    def test_greenhouse_connector_normalizes_jobs(self):
        payload = {
            "jobs": [
                {
                    "id": 98765,
                    "internal_job_id": 111,
                    "requisition_id": "REQ-42",
                    "title": "Junior Python Engineer",
                    "absolute_url": "https://boards.greenhouse.io/acme/jobs/98765?gh_src=abc",
                    "location": {"name": "Bengaluru, India"},
                    "updated_at": "2026-12-01T10:00:00Z",
                    "first_published": "2026-11-28T09:00:00Z",
                    "content": "&lt;p&gt;Build APIs with Python &amp; SQL.&lt;/p&gt;",
                    "departments": [{"name": "Engineering"}],
                    "offices": [{"name": "Bengaluru HQ", "location": "Bengaluru, India"}],
                    "pay_input_ranges": [
                        {"min_cents": 120000000, "max_cents": 160000000, "currency_type": "INR"}
                    ],
                    "metadata": [{"name": "Employment Type", "value": "Full-Time"}],
                }
            ]
        }
        session = FakeSession(lambda m, u, **kw: FakeResponse(200, payload=payload))
        src = SourceConfig(
            name="Greenhouse: Acme",
            kind="greenhouse",
            identifier="acme",
            company="Acme Corp",
        )
        jobs, err = GreenhouseConnector(src).fetch(session)
        self.assertIsNone(err)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(session.calls[0][2]["params"]["pay_transparency"], "true")
        job = jobs[0]
        self.assertEqual(job.salary_min, 1200000.0)
        self.assertEqual(job.salary_max, 1600000.0)
        self.assertEqual(job.currency, "INR")
        self.assertEqual(job.raw["offices"], ["Bengaluru, India"])
        self.assertEqual(job.title, "Junior Python Engineer")
        self.assertEqual(job.company, "Acme Corp")
        self.assertEqual(job.location, "Bengaluru, India")
        self.assertEqual(job.external_id, "98765")
        self.assertEqual(job.url, "https://boards.greenhouse.io/acme/jobs/98765")
        self.assertEqual(
            job.raw["original_url"],
            "https://boards.greenhouse.io/acme/jobs/98765?gh_src=abc",
        )
        self.assertEqual(job.posted_at, "2026-11-28")
        self.assertEqual(job.job_type, "Full-Time")
        self.assertIn("Build APIs with Python & SQL.", job.description)
        self.assertNotIn("<p>", job.description)
        self.assertEqual(job.raw["source_type"], "greenhouse")
        self.assertEqual(job.raw["requisition_id"], "REQ-42")

    def test_lever_connector_normalizes_jobs_and_eu_region(self):
        payload = [
            {
                "id": "lev-123",
                "text": "Backend Developer",
                "hostedUrl": "https://jobs.lever.co/acme/lev-123?utm_source=x",
                "applyUrl": "https://jobs.lever.co/acme/lev-123/apply",
                "workplaceType": "remote",
                "createdAt": 1733011200000,  # 2024-12-01T00:00:00Z
                "categories": {
                    "location": "India",
                    "commitment": "Full-time",
                },
                "descriptionPlain": "Work on distributed services.",
                "lists": [
                    {"text": "Requirements", "content": "<ul><li>Python</li><li>PostgreSQL</li></ul>"}
                ],
                "salaryRange": {
                    "min": 1200000,
                    "max": 1800000,
                    "currency": "INR",
                    "interval": "per-year-salary",
                },
            }
        ]
        session = FakeSession(lambda m, u, **kw: FakeResponse(200, payload=payload))
        src = SourceConfig(
            name="Lever: Acme",
            kind="lever",
            identifier="acme",
            company="Acme",
            options={"region": "eu"},
        )
        jobs, err = LeverConnector(src).fetch(session)
        self.assertIsNone(err)
        self.assertEqual(len(jobs), 1)
        self.assertTrue(session.calls[0][1].startswith("https://api.eu.lever.co/v0/postings/acme"))
        job = jobs[0]
        self.assertEqual(job.external_id, "lev-123")
        self.assertEqual(job.location, "India (Remote)")
        self.assertEqual(job.job_type, "Full-time")
        self.assertEqual(job.posted_at, "2024-12-01")
        self.assertEqual(job.url, "https://jobs.lever.co/acme/lev-123")
        self.assertEqual(job.raw["application_url"], "https://jobs.lever.co/acme/lev-123/apply")
        self.assertEqual(job.raw["salary_min"], 1200000.0)
        self.assertEqual(job.raw["currency"], "INR")
        self.assertIn("Requirements", job.description)
        self.assertIn("PostgreSQL", job.description)

    def test_ashby_connector_filters_unlisted_and_extracts_compensation(self):
        payload = {
            "organizationName": "Acme AI",
            "jobs": [
                {
                    "id": "ash-1",
                    "title": "Software Engineer",
                    "isListed": True,
                    "isRemote": True,
                    "workplaceType": "Hybrid",
                    "employmentType": "FullTime",
                    "location": "Bengaluru",
                    "address": {"postalAddress": {"addressCountry": "IN"}},
                    "jobUrl": "https://jobs.ashbyhq.com/acme/ash-1",
                    "applyUrl": "https://jobs.ashbyhq.com/acme/ash-1/application",
                    "publishedAt": "2026-12-02T12:00:00Z",
                    "descriptionPlain": "Python, FastAPI, Docker.",
                    "compensation": {
                        "compensationTierSummary": "$100K – $130K",
                        "compensationTiers": [
                            {
                                "components": [
                                    {"compensationType": "Salary", "minValue": 100000, "maxValue": 130000, "currencyCode": "USD"},
                                    {"compensationType": "EquityCashValue", "minValue": 50000, "maxValue": 80000, "currencyCode": "USD"},
                                ]
                            }
                        ],
                    },
                },
                {
                    "id": "ash-hidden",
                    "title": "Secret Role",
                    "isListed": False,
                    "jobUrl": "https://jobs.ashbyhq.com/acme/ash-hidden",
                },
            ],
        }
        session = FakeSession(lambda m, u, **kw: FakeResponse(200, payload=payload))
        src = SourceConfig(name="Ashby: Acme", kind="ashby", identifier="acme")
        jobs, err = AshbyConnector(src).fetch(session)
        self.assertIsNone(err)
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job.company, "Acme AI")
        self.assertEqual(job.location, "Bengaluru")
        self.assertEqual(job.raw["address_country"], "IN")
        self.assertEqual(job.raw["work_mode"], "hybrid")
        self.assertEqual(job.job_type, "Full-time")
        self.assertEqual(job.salary, "$100K – $130K")
        self.assertEqual(job.raw["salary_min"], 100000.0)
        self.assertEqual(job.raw["salary_max"], 130000.0)
        self.assertEqual(job.raw["currency"], "USD")
        self.assertEqual(job.raw["application_url"], "https://jobs.ashbyhq.com/acme/ash-1/application")

    def test_workday_connector_paginates_and_fetches_details(self):
        def handler(method, url, **kwargs):
            if method == "POST" and url.endswith("/wday/cxs/acme/External/jobs"):
                offset = kwargs["json"]["offset"]
                if offset == 0:
                    return FakeResponse(
                        200,
                        payload={
                            "total": 2,
                            "jobPostings": [
                                {
                                    "title": "Junior Engineer",
                                    "externalPath": "/job/India/Junior-Engineer_R-1",
                                    "locationsText": "India",
                                    "postedOn": "Posted Today",
                                    "bulletFields": ["R-1", "Full-time"],
                                }
                            ],
                        },
                    )
                return FakeResponse(
                    200,
                    payload={
                        "total": 2,
                        "jobPostings": [
                            {
                                "title": "QA Engineer",
                                "externalPath": "/job/Remote/QA-Engineer_R-2",
                                "locationsText": "Remote",
                                "postedOn": "Posted 30+ Days Ago",
                                "bulletFields": ["R-2"],
                            }
                        ],
                    },
                )
            if method == "GET" and url.endswith("/job/India/Junior-Engineer_R-1"):
                return FakeResponse(
                    200,
                    payload={
                        "jobPostingInfo": {
                            "jobReqId": "R-1",
                            "jobDescription": "<p>Python &amp; SQL</p>",
                            "externalUrl": "https://acme.wd5.myworkdayjobs.com/en-US/External/job/India/Junior-Engineer_R-1",
                            "startDate": "2026-12-03",
                            "timeType": "Full time",
                            "remoteType": "Hybrid",
                            "location": "Hyderabad, India",
                        }
                    },
                )
            # Second detail call fails -> connector should still keep the posting
            return FakeResponse(500)

        session = FakeSession(handler)
        src = SourceConfig(
            name="Workday: Acme",
            kind="workday",
            url="https://acme.wd5.myworkdayjobs.com/en-US/External",
            company="Acme",
            options={"page_size": 1, "max_pages": 5, "max_retries": 0},
        )
        jobs, err = WorkdayConnector(src).fetch(session)
        self.assertIsNone(err)
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0].external_id, "R-1")
        self.assertEqual(jobs[0].location, "Hyderabad, India")
        self.assertEqual(jobs[0].posted_at, "2026-12-03")
        self.assertEqual(jobs[0].description, "Python & SQL")
        self.assertEqual(jobs[0].raw["work_mode"], "hybrid")
        self.assertEqual(jobs[1].external_id, "R-2")
        self.assertIsNone(jobs[1].posted_at)

    def test_retry_on_429_and_timeout_and_no_bypass_on_403(self):
        sleeps = []
        attempts = {"count": 0}

        def handler_429(method, url, **kwargs):
            attempts["count"] += 1
            if attempts["count"] == 1:
                return FakeResponse(429, headers={"Retry-After": "2"})
            if attempts["count"] == 2:
                raise requests.Timeout("slow")
            return FakeResponse(200, payload={"jobs": []})

        session = FakeSession(handler_429)
        src = SourceConfig(
            name="GH",
            kind="greenhouse",
            identifier="acme",
            options={"max_retries": 3},
        )
        jobs, err = GreenhouseConnector(src, sleep_fn=sleeps.append).fetch(session)
        self.assertIsNone(err)
        self.assertEqual(jobs, [])
        self.assertEqual(attempts["count"], 3)
        self.assertEqual(sleeps[0], 2.0)

        # 403 must not retry or bypass access controls
        forbidden_calls = {"n": 0}

        def handler_403(method, url, **kwargs):
            forbidden_calls["n"] += 1
            return FakeResponse(403)

        session_403 = FakeSession(handler_403)
        jobs, err = GreenhouseConnector(
            SourceConfig(name="GH", kind="greenhouse", identifier="private"),
            sleep_fn=sleeps.append,
        ).fetch(session_403)
        self.assertEqual(jobs, [])
        self.assertIsNotNone(err)
        self.assertEqual(forbidden_calls["n"], 1)

    def test_max_bytes_limit_enforced(self):
        big = b"{" + b" " * 2000 + b"}"
        session = FakeSession(lambda m, u, **kw: FakeResponse(200, raw_bytes=big))
        src = SourceConfig(name="GH", kind="greenhouse", identifier="acme")
        jobs, err = GreenhouseConnector(src).fetch(session, max_bytes=500)
        self.assertEqual(jobs, [])
        self.assertIsNotNone(err)
        self.assertIn("larger than 500 bytes", err.error)

    def test_rss_connector_and_load_sources(self):
        rss_xml = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
        <item><title>Acme: Python Dev</title><link>https://example.com/1?utm_source=a</link>
        <description>Remote</description></item></channel></rss>"""
        session = FakeSession(lambda m, u, **kw: FakeResponse(200, raw_bytes=rss_xml))
        src = SourceConfig(name="RSS", kind="rss", url="https://example.com/feed.xml")
        jobs, err = fetch_source(session, src)
        self.assertIsNone(err)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].raw["source_type"], "rss")

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sources.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "feeds": [{"name": "FeedA", "url": "https://a.com/rss", "enabled": True}],
                        "sources": [
                            {"name": "GH", "kind": "greenhouse", "identifier": "stripe", "enabled": True},
                            {"name": "Disabled", "kind": "lever", "identifier": "off", "enabled": False},
                        ],
                    },
                    fh,
                )
            loaded = load_sources(path)
            self.assertEqual([(s.name, s.kind) for s in loaded], [("FeedA", "rss"), ("GH", "greenhouse")])

        with self.assertRaises(ValueError):
            build_connector(SourceConfig(name="Bad", kind="unknown_ats"))

    def test_smartrecruiters_connector_normalizes_and_paginates(self):
        def handler(method, url, **kwargs):
            if url.endswith("/postings"):
                offset = (kwargs.get("params") or {}).get("offset", 0)
                if offset == 0:
                    return FakeResponse(
                        200,
                        payload={
                            "totalFound": 2,
                            "content": [
                                {
                                    "id": "sr-1",
                                    "name": "Junior Backend Engineer",
                                    "releasedDate": "2026-12-01T10:00:00Z",
                                    "location": {"city": "Bengaluru", "region": "KA", "country": "in", "remote": False, "hybrid": True},
                                    "typeOfEmployment": {"label": "Full-time"},
                                    "experienceLevel": {"id": "entry_level"},
                                }
                            ],
                        },
                    )
                return FakeResponse(
                    200,
                    payload={
                        "totalFound": 2,
                        "content": [
                            {
                                "id": "",
                                "name": "Invalid Missing ID",
                            }
                        ],
                    },
                )
            if url.endswith("/postings/sr-1"):
                return FakeResponse(
                    200,
                    payload={
                        "postingUrl": "https://jobs.smartrecruiters.com/Acme/sr-1",
                        "applyUrl": "https://jobs.smartrecruiters.com/Acme/sr-1?apply=true",
                        "jobAd": {
                            "sections": {
                                "jobDescription": {"title": "Role", "text": "<p>Python and FastAPI services.</p>"},
                            }
                        },
                    },
                )
            raise AssertionError(f"Unexpected URL: {url}")

        session = FakeSession(handler)
        src = SourceConfig(
            name="SR: Acme",
            kind="smartrecruiters",
            identifier="Acme",
            company="Acme",
            options={"page_size": 1, "max_pages": 2, "fetch_details": True},
        )
        jobs, err, fstats = fetch_source_with_stats(session, src)
        self.assertIsNone(err)
        self.assertEqual(fstats.raw_count, 2)
        self.assertEqual(fstats.parsed_count, 1)
        self.assertEqual(fstats.skipped_reasons.get("missing_title_or_id"), 1)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].external_id, "sr-1")
        self.assertIn("Hybrid", jobs[0].location)
        self.assertIn("FastAPI", jobs[0].description)

    def test_workable_connector_groups_multi_location_shortcodes(self):
        payload = {
            "name": "Acme Works",
            "jobs": [
                {
                    "shortcode": "WK100",
                    "title": "Python Developer",
                    "url": "https://apply.workable.com/acme/j/WK100/?utm_source=board",
                    "city": "Bengaluru",
                    "state": "KA",
                    "country": "India",
                    "telecommuting": False,
                    "published_on": "2026-12-03",
                    "type": "Full-time",
                    "description": "<p>Build backend APIs.</p>",
                },
                {
                    "shortcode": "WK100",
                    "title": "Python Developer",
                    "url": "https://apply.workable.com/acme/j/WK100/",
                    "city": "Hyderabad",
                    "state": "TS",
                    "country": "India",
                    "telecommuting": True,
                    "published_on": "2026-12-03",
                    "type": "Full-time",
                    "description": "<p>Build backend APIs.</p>",
                },
            ],
        }
        session = FakeSession(lambda m, u, **kw: FakeResponse(200, payload=payload))
        src = SourceConfig(name="WK: Acme", kind="workable", identifier="acme")
        jobs, err, fstats = fetch_source_with_stats(session, src)
        self.assertIsNone(err)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(fstats.raw_count, 2)
        self.assertEqual(jobs[0].external_id, "WK100")
        self.assertIn("Bengaluru", jobs[0].location)
        self.assertIn("Hyderabad", jobs[0].location)
        self.assertIn("Remote", jobs[0].location)

    def test_recruitee_connector_normalizes_offers_and_salary(self):
        payload = {
            "offers": [
                {
                    "id": 987,
                    "title": "Backend Engineer",
                    "careers_url": "https://acme.recruitee.com/o/backend-engineer",
                    "careers_apply_url": "https://acme.recruitee.com/o/backend-engineer/c/new",
                    "location": "Bengaluru, India",
                    "remote": False,
                    "hybrid": True,
                    "country_code": "IN",
                    "employment_type_code": "fulltime",
                    "created_at": "2026-12-02T09:00:00Z",
                    "description": "<p>Python and PostgreSQL.</p>",
                    "requirements": "<p>0-2 years experience.</p>",
                    "salary": {"currency": "INR", "min": 1000000, "max": 1500000, "period": "year"},
                }
            ]
        }
        session = FakeSession(lambda m, u, **kw: FakeResponse(200, payload=payload))
        src = SourceConfig(name="RC: Acme", kind="recruitee", identifier="acme", company="Acme")
        jobs, err = RecruiteeConnector(src).fetch(session)
        self.assertIsNone(err)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].external_id, "987")
        self.assertEqual(jobs[0].job_type, "Full-time")
        self.assertEqual(jobs[0].salary_min, 1000000.0)
        self.assertEqual(jobs[0].currency, "INR")
        self.assertEqual(jobs[0].raw["application_url"], "https://acme.recruitee.com/o/backend-engineer/c/new")

    def test_teamtailor_connector_parses_rss_and_json_ld(self):
        rss = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:tt="https://teamtailor.com/rss">
  <channel>
    <title>Acme Careers</title>
    <item>
      <title>Platform Engineer</title>
      <link>https://careers.acme.test/jobs/445566-platform-engineer</link>
      <description><![CDATA[<p>Summary</p>]]></description>
      <pubDate>Fri, 04 Dec 2026 10:00:00 GMT</pubDate>
    </item>
  </channel>
</rss>"""
        html_detail = b"""<html><head><script type="application/ld+json">
        {"@type": "JobPosting", "jobLocation": {"address": {"addressLocality": "Bengaluru", "addressCountry": "IN"}}, "employmentType": "FULL_TIME", "description": "<p>Kubernetes and Go services.</p>"}
        </script></head></html>"""

        def handler(method, url, **kwargs):
            if url.endswith("/jobs.rss"):
                return FakeResponse(200, raw_bytes=rss)
            return FakeResponse(200, raw_bytes=html_detail)

        session = FakeSession(handler)
        src = SourceConfig(
            name="TT: Acme",
            kind="teamtailor",
            url="https://careers.acme.test",
            company="Acme",
            options={"fetch_details": True},
        )
        jobs, err = TeamtailorConnector(src).fetch(session)
        self.assertIsNone(err)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].external_id, "445566")
        self.assertEqual(jobs[0].location, "Bengaluru, IN")
        self.assertIn("Kubernetes", jobs[0].description)


if __name__ == "__main__":
    unittest.main()
