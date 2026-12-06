"""Ollama client with strict JSON parsing and defensive fallbacks."""

from __future__ import annotations

import json
import re
import time
from typing import Any

import requests

from .models import AIResult, Job
from .normalize import truncate

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)

SYSTEM_PROMPT = """You are a strict job-matching assistant.
Return exactly ONE JSON object and nothing else. No markdown, no code fences.
Schema:
{
  "score": <integer 0-100, fit for the candidate>,
  "eligible": <true|false, whether the candidate should apply>,
  "summary": "<max 400 characters, factual>",
  "skills_matched": ["..."],
  "skills_missing": ["..."],
  "job_type": "<Full-time|Part-time|Contract|Internship|Freelance|Temporary|Unknown>",
  "experience": "<required experience, e.g. '0-2 years' or 'Not stated'>"
}
Use only evidence in the job text. Never invent skills or requirements."""


class OllamaError(RuntimeError):
    pass


def extract_json_object(text: str) -> dict[str, Any]:
    """Parse a JSON object even when the model wraps it in prose/fences."""
    if isinstance(text, dict):
        return text
    if not isinstance(text, str) or not text.strip():
        raise ValueError("empty model response")

    cleaned = text.strip().lstrip("\ufeff").strip()
    cleaned = _FENCE_RE.sub("", cleaned).strip()

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    if start < 0:
        raise ValueError("no JSON object found in model response")

    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(cleaned)):
        char = cleaned[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                candidate = cleaned[start : index + 1]
                try:
                    parsed = json.loads(candidate)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"invalid JSON object: {exc}") from exc
                if not isinstance(parsed, dict):
                    raise ValueError("model response JSON is not an object")
                return parsed

    raise ValueError("unterminated JSON object in model response")


def _coerce_score(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    number: float
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        match = re.search(r"-?\d+(?:\.\d+)?", value)
        if not match:
            return 0
        number = float(match.group(0))
    else:
        return 0
    # Models sometimes answer on a 0..1 scale.
    if isinstance(value, float) and 0 < number <= 1:
        number *= 100
    elif isinstance(value, str) and "." in value and 0 < number <= 1:
        number *= 100
    return max(0, min(100, int(round(number))))


def _coerce_bool(value: Any, score: int) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().casefold() in {"true", "yes", "1", "eligible"}
    return score >= 50


def _coerce_list(value: Any, limit: int = 25) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = re.split(r"[,;\n]", value)
    elif isinstance(value, (list, tuple, set)):
        parts = list(value)
    else:
        parts = [value]
    out: list[str] = []
    for part in parts:
        text = str(part).strip()
        if text and text not in out:
            out.append(truncate(text, 80))
    return out[:limit]


def normalize_ai_result(data: dict[str, Any]) -> AIResult:
    score = _coerce_score(data.get("score", data.get("match_score", 0)))
    job_type = str(data.get("job_type") or data.get("type") or "").strip()
    experience = str(data.get("experience") or data.get("experience_required") or "").strip()
    return AIResult(
        score=score,
        eligible=_coerce_bool(data.get("eligible"), score),
        summary=truncate(str(data.get("summary") or data.get("reason") or "").strip(), 400),
        skills_matched=_coerce_list(data.get("skills_matched", data.get("matched_skills"))),
        skills_missing=_coerce_list(data.get("skills_missing", data.get("missing_skills"))),
        job_type=truncate(job_type, 50),
        experience=truncate(experience, 100),
        raw=data,
    )


class OllamaClient:
    def __init__(
        self,
        base_url: str,
        model: str,
        timeout: float = 180.0,
        session: requests.Session | None = None,
        retries: int = 2,
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.session = session or requests.Session()
        self.retries = retries

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def health(self, timeout: float = 5.0) -> dict[str, Any]:
        try:
            response = self.session.get(self._url("/api/tags"), timeout=timeout)
            response.raise_for_status()
            models = [m.get("name", "") for m in response.json().get("models", [])]
            present = self.model in models or any(
                m.split(":")[0] == self.model for m in models
            )
            return {"ok": True, "model_present": present, "models": models}
        except requests.RequestException as exc:
            return {"ok": False, "model_present": False, "models": [], "error": str(exc)}
        except ValueError as exc:
            return {"ok": False, "model_present": False, "models": [], "error": f"bad JSON: {exc}"}

    def _request_json(self, payload: dict[str, Any]) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                response = self.session.post(
                    self._url("/api/chat"), json=payload, timeout=self.timeout
                )
                if response.status_code == 404:
                    raise OllamaError(
                        f"model {self.model!r} is not available on the Ollama server"
                    )
                response.raise_for_status()
                return response.json()
            except OllamaError:
                raise
            except requests.Timeout as exc:
                last_error = exc
            except requests.ConnectionError as exc:
                last_error = exc
            except requests.HTTPError as exc:
                body = ""
                try:
                    body = exc.response.text[:300]
                except Exception:
                    pass
                raise OllamaError(f"Ollama HTTP error: {exc}; {body}") from exc
            except ValueError as exc:
                raise OllamaError(f"Ollama returned invalid JSON: {exc}") from exc
            if attempt < self.retries:
                time.sleep(1.5 * (attempt + 1))
        raise OllamaError(f"Ollama request failed after retries: {last_error}")

    def score_job(self, job: Job, profile: dict[str, Any]) -> AIResult:
        prompt = (
            "CANDIDATE PROFILE\n"
            f"Skills: {', '.join(map(str, profile.get('skills', []))) or 'not provided'}\n"
            f"Target roles: {', '.join(map(str, profile.get('target_roles', []))) or 'any'}\n"
            f"Preferred locations: {', '.join(map(str, profile.get('allowed_locations', []))) or 'any'}\n"
            f"Maximum experience expected by candidate: {profile.get('max_years_experience', 2)} years\n\n"
            "JOB\n"
            f"Title: {truncate(job.title, 300)}\n"
            f"Company: {truncate(job.company, 200) or 'unknown'}\n"
            f"Location: {truncate(job.location, 200) or 'unknown'}\n"
            f"Posted: {job.posted_at or 'unknown'}\n"
            f"Job type: {truncate(job.job_type, 100) or 'unknown'}\n"
            f"Description:\n{truncate(job.description, 6000)}\n\n"
            "Score the fit from 0 to 100 and return the JSON object."
        )
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "stream": False,
            "format": "json",
            "options": {"temperature": 0, "top_p": 0.9, "seed": 42, "num_predict": 600},
        }
        data = self._request_json(payload)
        content = (
            (data.get("message") or {}).get("content")
            or data.get("response")
            or ""
        )
        try:
            parsed = extract_json_object(content)
        except ValueError as exc:
            raise OllamaError(
                f"could not parse JSON from model response: {exc}; "
                f"preview={truncate(str(content), 300)!r}"
            ) from exc
        return normalize_ai_result(parsed)
