import unittest
from unittest.mock import patch

import requests

from jobfinder.ollama_client import (
    OllamaClient,
    OllamaError,
    extract_json_object,
    normalize_ai_result,
)


class ExtractJsonTests(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(extract_json_object('{"score": 80}'), {"score": 80})

    def test_fenced(self):
        self.assertEqual(
            extract_json_object('```json\n{"score": 80}\n```'), {"score": 80}
        )

    def test_prose_wrapped(self):
        text = 'Here is the result:\n{"score": 75, "summary": "ok"}\nThanks!'
        self.assertEqual(extract_json_object(text)["score"], 75)

    def test_braces_inside_strings(self):
        text = '{"summary": "use {curly} braces", "score": 60}'
        self.assertEqual(extract_json_object(text)["summary"], "use {curly} braces")

    def test_invalid_raises(self):
        with self.assertRaises(ValueError):
            extract_json_object("no json here")
        with self.assertRaises(ValueError):
            extract_json_object('{"score": ')

    def test_score_normalization(self):
        self.assertEqual(normalize_ai_result({"score": 0.85}).score, 85)
        self.assertEqual(normalize_ai_result({"score": "87/100"}).score, 87)
        self.assertEqual(normalize_ai_result({"score": 250}).score, 100)
        self.assertEqual(normalize_ai_result({"score": -5}).score, 0)

    def test_list_normalization(self):
        result = normalize_ai_result(
            {"score": 70, "skills_matched": "python, sql\nGit"}
        )
        self.assertEqual(result.skills_matched, ["python", "sql", "Git"])


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, json=None, timeout=None):
        self.calls.append(("post", url, json))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get(self, url, timeout=None):
        self.calls.append(("get", url, None))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class OllamaClientTests(unittest.TestCase):
    def test_health_reports_model(self):
        session = FakeSession(
            [FakeResponse(200, {"models": [{"name": "qwen2.5:7b"}]})]
        )
        client = OllamaClient("http://localhost:11434", "qwen2.5:7b", session=session)
        health = client.health()
        self.assertTrue(health["ok"])
        self.assertTrue(health["model_present"])

    def test_health_connection_error(self):
        session = FakeSession([requests.ConnectionError("refused")])
        client = OllamaClient("http://localhost:11434", "qwen2.5:7b", session=session)
        health = client.health()
        self.assertFalse(health["ok"])
        self.assertIn("refused", health["error"])

    def test_score_job_parses_message_content(self):
        content = (
            '{"score": 91, "eligible": true, "summary": "great", '
            '"skills_matched": ["python"], "skills_missing": [], '
            '"job_type": "Full-time", "experience": "0-2 years"}'
        )
        session = FakeSession([FakeResponse(200, {"message": {"content": content}})])
        client = OllamaClient("http://localhost:11434", "qwen2.5:7b", session=session)
        result = client.score_job(
            type("J", (), {"title": "T", "company": "C", "location": "R",
                           "posted_at": None, "job_type": "", "description": "d"})(),
            {"skills": ["python"], "target_roles": [], "allowed_locations": [], "max_years_experience": 2},
        )
        self.assertEqual(result.score, 91)
        self.assertTrue(result.eligible)
        self.assertEqual(result.skills_matched, ["python"])

    def test_404_model_missing_is_clear(self):
        session = FakeSession([FakeResponse(404, text="model not found")])
        client = OllamaClient("http://localhost:11434", "missing", session=session)
        with self.assertRaises(OllamaError) as ctx:
            client.score_job(
                type("J", (), {"title": "T", "company": "C", "location": "R",
                               "posted_at": None, "job_type": "", "description": "d"})(),
                {"skills": [], "target_roles": [], "allowed_locations": [], "max_years_experience": 2},
            )
        self.assertIn("not available", str(ctx.exception))

    @patch("jobfinder.ollama_client.time.sleep", lambda *_: None)
    def test_retries_connection_error(self):
        content = '{"score": 70, "eligible": true, "summary": "ok"}'
        session = FakeSession(
            [
                requests.ConnectionError("blip"),
                FakeResponse(200, {"message": {"content": content}}),
            ]
        )
        client = OllamaClient(
            "http://localhost:11434", "qwen2.5:7b", session=session, retries=1
        )
        result = client.score_job(
            type("J", (), {"title": "T", "company": "C", "location": "R",
                           "posted_at": None, "job_type": "", "description": "d"})(),
            {"skills": [], "target_roles": [], "allowed_locations": [], "max_years_experience": 2},
        )
        self.assertEqual(result.score, 70)

    def test_fenced_model_output_is_accepted(self):
        content = '```json\n{"score": 55, "eligible": false, "summary": "meh"}\n```'
        session = FakeSession([FakeResponse(200, {"message": {"content": content}})])
        client = OllamaClient("http://localhost:11434", "m", session=session)
        result = client.score_job(
            type("J", (), {"title": "T", "company": "C", "location": "R",
                           "posted_at": None, "job_type": "", "description": "d"})(),
            {"skills": [], "target_roles": [], "allowed_locations": [], "max_years_experience": 2},
        )
        self.assertEqual(result.score, 55)
        self.assertFalse(result.eligible)

    def test_prompt_includes_resume_excerpt(self):
        content = '{"score": 70, "eligible": true, "summary": "ok"}'
        session = FakeSession([FakeResponse(200, {"message": {"content": content}})])
        client = OllamaClient("http://localhost:11434", "m", session=session)
        client.score_job(
            type("J", (), {"title": "T", "company": "C", "location": "R",
                           "posted_at": None, "job_type": "", "description": "d"})(),
            {
                "skills": [],
                "target_roles": [],
                "allowed_locations": [],
                "max_years_experience": 2,
                "resume": "Jane Doe\nPython backend engineer",
            },
        )
        prompt = session.calls[0][2]["messages"][1]["content"]
        self.assertIn("RESUME EXCERPT", prompt)
        self.assertIn("Jane Doe", prompt)


if __name__ == "__main__":
    unittest.main()
