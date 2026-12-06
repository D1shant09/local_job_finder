"""Notion synchronization using the 2025-09-03 data-source API.

The project's real database uses these exact property names/types:

    Job Title (title)        Company (rich_text)      Skills Matched (rich_text)
    AI Summary (rich_text)   Source (rich_text)       Data Found (date)
    Job Type (select)        Skills Missing (rich_text) Apply URL (url)
    Location (select)        Experience (rich_text)   "Status " (status)
    Match Score (number)

Property lookup is schema-driven, so the trailing space in ``"Status "`` and
any future renames do not break the payload.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from .models import AIResult, Job

try:  # pragma: no cover - exercised only when the dependency is missing
    from notion_client import Client
except Exception:  # pragma: no cover
    Client = None  # type: ignore[assignment]

TEXT_LIMIT = 1900
TEXT_OBJECTS_LIMIT = 100

ALIASES: dict[str, tuple[str, ...]] = {
    "title": ("Job Title", "Title", "Name", "Role", "Position"),
    "company": ("Company", "Employer", "Organization"),
    "url": ("Apply URL", "Job URL", "Apply Link", "URL", "Link"),
    "source": ("Source", "Board", "Platform"),
    "date": ("Data Found", "Date Found", "Date", "Posted", "Posted Date"),
    "job_type": ("Job Type", "Employment Type", "Type"),
    "location": ("Location", "Region"),
    "experience": ("Experience", "Experience Required", "Years of Experience"),
    "score": ("Match Score", "Score", "Match"),
    "summary": ("AI Summary", "Summary", "AI Notes"),
    "skills_matched": ("Skills Matched", "Matched Skills"),
    "skills_missing": ("Skills Missing", "Missing Skills"),
    "status": ("Status", "Status ", "Application Status"),
}

_SUPPORTED_TYPES = {
    "title",
    "rich_text",
    "url",
    "select",
    "multi_select",
    "status",
    "number",
    "date",
    "checkbox",
    "email",
    "phone_number",
}


class NotionError(RuntimeError):
    pass


class NotionSchemaError(NotionError):
    pass


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").casefold())


@dataclass
class ResolvedSchema:
    data_source_id: str
    database_id: str
    title: str
    properties: dict[str, dict]

    def find(self, key: str) -> tuple[str, dict] | None:
        aliases = ALIASES.get(key, (key,))
        for alias in aliases:
            if alias in self.properties:
                return alias, self.properties[alias]
        wanted = {_norm(a) for a in aliases}
        for name, prop in self.properties.items():
            if _norm(name) in wanted:
                return name, prop
        # Type-based fallback for the title column.
        if key == "title":
            for name, prop in self.properties.items():
                if prop.get("type") == "title":
                    return name, prop
        return None

    def summary(self) -> list[dict[str, str]]:
        return [
            {"name": name, "type": str(prop.get("type"))}
            for name, prop in self.properties.items()
        ]


def _text_objects(content: Any) -> list[dict]:
    text = ("" if content is None else str(content)).replace("\x00", "").strip()
    if not text:
        return []
    chunks = [text[i : i + TEXT_LIMIT] for i in range(0, len(text), TEXT_LIMIT)]
    return [
        {"type": "text", "text": {"content": chunk}}
        for chunk in chunks[:TEXT_OBJECTS_LIMIT]
        if chunk
    ]


def _clean_url(value: Any) -> str | None:
    text = ("" if value is None else str(value)).strip()
    if re.match(r"^https?://\S+$", text, re.I):
        return text
    return None


def _clean_date(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = ("" if value is None else str(value)).strip()
    if not text:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date().isoformat()
    except ValueError:
        return None


def _clean_number(value: Any) -> int | float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return int(number) if number.is_integer() else round(number, 2)


def _select_name(value: Any) -> str | None:
    text = ("" if value is None else str(value)).replace("\x00", "").strip()
    return text[:100] if text else None


def _payload_for(
    prop_type: str, value: Any, prop: dict, key: str, status: str
) -> Any:
    if prop_type == "title":
        text = ("" if value is None else str(value)).replace("\x00", "").strip()
        return {"title": _text_objects(text[:2000] or "Untitled")}
    if prop_type == "rich_text":
        if isinstance(value, (list, tuple, set)):
            value = ", ".join(str(v) for v in value)
        return {"rich_text": _text_objects(value)}
    if prop_type == "url":
        return {"url": _clean_url(value)}
    if prop_type == "date":
        cleaned = _clean_date(value)
        return {"date": {"start": cleaned} if cleaned else None}
    if prop_type == "number":
        return {"number": _clean_number(value)}
    if prop_type == "checkbox":
        return {"checkbox": bool(value)}
    if prop_type == "email":
        text = ("" if value is None else str(value)).strip()
        return {"email": text[:200] if "@" in text else None}
    if prop_type == "phone_number":
        text = ("" if value is None else str(value)).strip()
        return {"phone_number": text[:200] or None}
    if prop_type == "multi_select":
        if isinstance(value, str):
            items = [v.strip() for v in re.split(r"[,;\n]", value) if v.strip()]
        elif isinstance(value, (list, tuple, set)):
            items = [str(v).strip() for v in value if str(v).strip()]
        else:
            items = []
        return {"multi_select": [{"name": i[:100]} for i in items[:100]]}
    if prop_type == "select":
        return {"select": {"name": _select_name(value)} if _select_name(value) else None}
    if prop_type == "status":
        options = [
            str(o.get("name"))
            for o in (prop.get("status") or {}).get("options", [])
            if o.get("name")
        ]
        wanted = _select_name(value) or _select_name(status)
        if options:
            if wanted not in options:
                wanted = status if status in options else options[0]
            return {"status": {"name": wanted}}
        # No options configured: omit instead of sending an invalid name.
        return None
    raise NotionSchemaError(f"unsupported property type {prop_type!r} for {key!r}")


def build_properties(
    schema: ResolvedSchema,
    job: Job,
    ai: AIResult,
    status: str = "Not started",
    strict: bool = False,
) -> dict[str, dict]:
    """Build a type-correct Notion properties payload for this schema."""
    values: dict[str, Any] = {
        "title": job.title or "Untitled",
        "company": job.company,
        "url": job.url,
        "source": job.source,
        "date": job.posted_at,
        "job_type": ai.job_type or job.job_type,
        "location": job.location,
        "experience": ai.experience,
        "score": ai.score,
        "summary": ai.summary,
        "skills_matched": ai.skills_matched,
        "skills_missing": ai.skills_missing,
        "status": status,
    }

    title_match = schema.find("title")
    if title_match is None:
        raise NotionSchemaError("target data source has no title property")

    payload: dict[str, dict] = {}
    missing: list[str] = []
    for key, value in values.items():
        match = schema.find(key)
        if match is None:
            missing.append(key)
            continue
        name, prop = match
        prop_type = str(prop.get("type") or "")
        if prop_type not in _SUPPORTED_TYPES:
            missing.append(key)
            continue
        if key != "status" and prop_type in {"rich_text", "select", "url", "date"}:
            if value in (None, "", [], ()):
                continue
        try:
            built = _payload_for(prop_type, value, prop, key, status)
        except NotionSchemaError:
            missing.append(key)
            continue
        if built is not None:
            payload[name] = built

    if strict and missing:
        raise NotionSchemaError(f"missing required properties: {', '.join(sorted(set(missing)))}")
    return payload


class NotionSync:
    def __init__(
        self,
        token: str,
        database_id: str | None = None,
        data_source_id: str | None = None,
        client: Any | None = None,
        status: str = "Not started",
    ):
        if client is None and Client is None:
            raise NotionError("notion-client is not installed")
        self.client = client or Client(auth=token)
        # The SDK attaches its own console handler; keep expected 404 probes
        # (data-source id vs database id) out of the CLI output.
        lib_logger = logging.getLogger("notion_client")
        lib_logger.setLevel(logging.ERROR)
        for handler in lib_logger.handlers:
            handler.setLevel(logging.ERROR)
        self.database_id = database_id or data_source_id or ""
        self.data_source_id = data_source_id or ""
        self.schema: ResolvedSchema | None = None
        self.status = status

    # ------------------------------------------------------------------
    def resolve(self) -> ResolvedSchema:
        """Resolve either a database ID or a data-source ID to a schema."""
        if self.schema is not None:
            return self.schema

        target = self.database_id
        if not target:
            raise NotionError("NOTION_DATABASE_ID is not set")

        # 1) The ID may already be a data-source ID (new API).
        try:
            ds = self.client.data_sources.retrieve(data_source_id=target)
            return self._from_data_source(ds)
        except Exception as first_error:
            ds_error = first_error

        # 2) Otherwise treat it as a database ID and take its first data source.
        try:
            db = self.client.databases.retrieve(database_id=target)
            sources = db.get("data_sources") or []
            if not sources:
                raise NotionError("database has no data sources")
            ds_id = sources[0]["id"]
            ds = self.client.data_sources.retrieve(data_source_id=ds_id)
            self.database_id = db.get("id", target)
            return self._from_data_source(ds)
        except Exception as second_error:
            raise NotionError(
                f"Could not access Notion target {target}. "
                "Open the database in Notion → ••• → Connections and add your "
                "integration, and verify NOTION_DATABASE_ID. "
                f"(data-source lookup: {ds_error}; database lookup: {second_error})"
            ) from second_error

    def _from_data_source(self, ds: dict) -> ResolvedSchema:
        ds_id = str(ds.get("id") or "")
        parent = ds.get("parent") or {}
        database_id = str(parent.get("database_id") or self.database_id)
        title_parts = ds.get("title") or []
        title = "".join(str(t.get("plain_text", "")) for t in title_parts)
        properties = ds.get("properties") or {}
        if not properties:
            raise NotionSchemaError("data source has no properties")
        self.data_source_id = ds_id
        self.database_id = database_id
        self.schema = ResolvedSchema(
            data_source_id=ds_id,
            database_id=database_id,
            title=title,
            properties=properties,
        )
        return self.schema

    # ------------------------------------------------------------------
    def build(self, job: Job, ai: AIResult, status: str | None = None) -> dict[str, dict]:
        schema = self.resolve()
        return build_properties(schema, job, ai, status or self.status)

    def find_existing(self, url: str) -> str | None:
        if not url:
            return None
        schema = self.resolve()
        match = schema.find("url")
        if match is None:
            return None
        name, prop = match
        prop_type = str(prop.get("type") or "")
        if prop_type == "url":
            query_filter = {"property": name, "url": {"equals": url}}
        elif prop_type == "rich_text":
            query_filter = {"property": name, "rich_text": {"equals": url}}
        else:
            return None
        try:
            result = self.client.data_sources.query(
                data_source_id=schema.data_source_id,
                filter=query_filter,
                page_size=1,
            )
        except Exception:
            # Query failure must not block creation; retries are still guarded
            # by the stored page ID in SQLite.
            return None
        results = result.get("results") or []
        if results:
            return str(results[0].get("id"))
        return None

    def create_page(self, job: Job, ai: AIResult, status: str | None = None) -> str:
        schema = self.resolve()
        properties = self.build(job, ai, status)
        page = self.client.pages.create(
            parent={"type": "data_source_id", "data_source_id": schema.data_source_id},
            properties=properties,
        )
        page_id = str(page.get("id") or "")
        if not page_id:
            raise NotionError("Notion returned no page id")
        return page_id

    def sync(self, job: Job, ai: AIResult, status: str | None = None) -> str:
        if job.notion_page_id:
            return job.notion_page_id
        existing = self.find_existing(job.url)
        if existing:
            return existing
        return self.create_page(job, ai, status)

    def archive_page(self, page_id: str) -> None:
        self.client.pages.update(page_id=page_id, in_trash=True)

    def check(self) -> dict[str, Any]:
        schema = self.resolve()
        return {
            "database_id": schema.database_id,
            "data_source_id": schema.data_source_id,
            "title": schema.title,
            "properties": schema.summary(),
        }

    @staticmethod
    def discover(token: str, limit: int = 20) -> list[dict[str, str]]:
        client = Client(auth=token)
        result = client.search(page_size=limit)
        found: list[dict[str, str]] = []
        for item in result.get("results", []):
            if item.get("object") != "data_source":
                continue
            title = "".join(
                str(t.get("plain_text", "")) for t in (item.get("title") or [])
            )
            found.append(
                {
                    "data_source_id": str(item.get("id")),
                    "title": title or "(untitled)",
                }
            )
        return found
