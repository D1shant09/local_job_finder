"""Command-line interface."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date

from .config import Settings
from .connectors import SourceConfig, fetch_source, load_sources
from .db import Database
from .models import AIResult, Job
from .notion_sync import NotionError, NotionSync
from .ollama_client import OllamaClient, OllamaError
from .pipeline import Pipeline
from .scheduler import build_scheduler, describe_schedule
from .search import SearchEngine, index_job_embeddings
from .sources import Feed, load_feeds

log = logging.getLogger("jobfinder")


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("notion_client").setLevel(logging.ERROR)


def _load_all_sources(settings: Settings) -> list[Feed | SourceConfig]:
    items: list[Feed | SourceConfig] = []
    if settings.feeds_file.exists():
        items.extend(load_feeds(settings.feeds_file))
        # Also pick up any direct ATS entries if placed inside feeds.json
        for src in load_sources(settings.feeds_file):
            if src.kind not in {"rss", "atom"}:
                items.append(src)
    if (
        settings.sources_file is not None
        and settings.sources_file.exists()
        and settings.sources_file.resolve() != settings.feeds_file.resolve()
    ):
        items.extend(load_sources(settings.sources_file))
    return items


def _build(settings: Settings, with_ollama: bool = True, with_notion: bool = True):
    db = Database(settings.db_path)
    feeds = _load_all_sources(settings)
    ollama = (
        OllamaClient(settings.ollama_url, settings.ollama_model, settings.ollama_timeout)
        if with_ollama and settings.ollama_url and settings.ollama_model
        else None
    )
    notion = (
        NotionSync(
            settings.notion_token,
            database_id=settings.notion_database_id,
            status=settings.notion_status,
        )
        if with_notion and settings.notion_token
        else None
    )
    return db, feeds, ollama, notion


# ----------------------------------------------------------------------
def cmd_check(args: argparse.Namespace, settings: Settings) -> int:
    ok = True
    errors = settings.validate()
    print("== Configuration ==")
    print(json.dumps(settings.redacted(), indent=2))
    if errors:
        ok = False
        print("\nConfiguration errors:")
        for err in errors:
            print(f"  ✗ {err}")
    else:
        print("  ✓ configuration values are valid")

    print("\n== SQLite ==")
    try:
        db = Database(settings.db_path)
        print(f"  ✓ {settings.db_path} (WAL) counts={db.counts()}")
        db.close()
    except Exception as exc:
        ok = False
        print(f"  ✗ {type(exc).__name__}: {exc}")

    print("\n== Feeds & Sources ==")
    try:
        feeds = load_feeds(settings.feeds_file)
        print(f"  ✓ {len(feeds)} enabled RSS/Atom feed(s)")
        for feed in feeds:
            print(f"    - {feed.name}: {feed.url}")
    except Exception as exc:
        ok = False
        print(f"  ✗ {type(exc).__name__}: {exc}")
    if settings.sources_file and settings.sources_file.exists():
        try:
            direct = [
                s
                for s in load_sources(settings.sources_file)
                if s.kind not in {"rss", "atom"} or settings.sources_file.resolve() != settings.feeds_file.resolve()
            ]
            print(f"  ✓ {len(direct)} enabled direct source(s) in {settings.sources_file}")
            for src in direct:
                print(f"    - [{src.kind}] {src.name}: {src.identifier or src.url}")
        except Exception as exc:
            ok = False
            print(f"  ✗ sources error: {type(exc).__name__}: {exc}")

    print("\n== Resume ==")
    if settings.resume_error:
        ok = False
        print(f"  ✗ {settings.resume_error}")
    elif settings.resume_path:
        print(f"  ✓ {settings.resume_path} ({len(settings.resume_text)} chars extracted)")
        print(f"    profile mode: {settings.profile_mode}")
    else:
        print("  - no resume found (optional); add resume.pdf or resume.txt to the project root")
        print(f"    profile mode: {settings.profile_mode} (falls back to USER_SKILLS/TARGET_ROLES)")

    print("\n== Ollama ==")
    health = OllamaClient(settings.ollama_url, settings.ollama_model).health()
    if health.get("ok") and health.get("model_present"):
        print(f"  ✓ {settings.ollama_url} reachable; model {settings.ollama_model!r} present")
        print(f"    available: {', '.join(health.get('models', []))}")
    else:
        ok = False
        print(f"  ✗ {health.get('error') or 'model missing'}")
        if health.get("models"):
            print(f"    available: {', '.join(health['models'])}")

    print("\n== Notion ==")
    try:
        notion = NotionSync(
            settings.notion_token,
            database_id=settings.notion_database_id,
            status=settings.notion_status,
        )
        info = notion.check()
        print(f"  ✓ data source {info['data_source_id']} (database {info['database_id']})")
        for prop in info["properties"]:
            print(f"    - {prop['name']!r}: {prop['type']}")
    except Exception as exc:
        ok = False
        print(f"  ✗ {type(exc).__name__}: {exc}")
        try:
            found = NotionSync.discover(settings.notion_token)
            if found:
                print("    Accessible data sources:")
                for item in found:
                    print(f"      {item['data_source_id']}  {item['title']}")
        except Exception:
            pass

    print("\nRESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def cmd_run(args: argparse.Namespace, settings: Settings) -> int:
    db, feeds, ollama, notion = _build(settings)
    try:
        if not feeds:
            print(f"ERROR: no feeds loaded from {settings.feeds_file}", file=sys.stderr)
            return 2
        pipeline = Pipeline(settings, db, feeds, ollama=ollama, notion=notion)
        stats = pipeline.run()
        print(json.dumps(stats.as_dict(), indent=2))
        return 0
    finally:
        db.close()


def cmd_retry(args: argparse.Namespace, settings: Settings) -> int:
    db, feeds, ollama, notion = _build(settings)
    try:
        pipeline = Pipeline(settings, db, feeds, ollama=ollama, notion=notion)
        stats = pipeline.retry_pending(limit=args.limit)
        print(json.dumps(stats.as_dict(), indent=2))
        return 0
    finally:
        db.close()


def cmd_schedule(args: argparse.Namespace, settings: Settings) -> int:
    db, feeds, ollama, notion = _build(settings)
    try:
        pipeline = Pipeline(settings, db, feeds, ollama=ollama, notion=notion)
        print(describe_schedule(settings))
        scheduler = build_scheduler(settings, pipeline, blocking=True)
        print("Scheduler running. Press Ctrl+C to stop.")
        try:
            scheduler.start()
        except (KeyboardInterrupt, SystemExit):
            print("Scheduler stopped.")
        return 0
    finally:
        db.close()


def cmd_list(args: argparse.Namespace, settings: Settings) -> int:
    db = Database(settings.db_path)
    try:
        rows = db.list_jobs(status=args.status, limit=args.limit)
        if not rows:
            print("No jobs.")
            return 0
        fmt = "{:<6} {:<12} {:<4} {:<42} {:<20} {}"
        print(fmt.format("ID", "STATUS", "AI", "TITLE", "COMPANY", "URL"))
        for row in rows:
            print(
                fmt.format(
                    row["id"],
                    row["status"],
                    row["ai_score"] if row["ai_score"] is not None else "-",
                    (row["title"] or "")[:42],
                    (row["company"] or "")[:20],
                    (row["url"] or "")[:70],
                )
            )
        print(f"\nCounts: {db.counts()}")
        return 0
    finally:
        db.close()


def cmd_schema(args: argparse.Namespace, settings: Settings) -> int:
    notion = NotionSync(
        settings.notion_token,
        database_id=settings.notion_database_id,
        status=settings.notion_status,
    )
    print(json.dumps(notion.check(), indent=2))
    return 0


def cmd_discover(args: argparse.Namespace, settings: Settings) -> int:
    found = NotionSync.discover(settings.notion_token)
    if not found:
        print("No accessible data sources. Share the database with your integration.")
        return 1
    for item in found:
        print(f"{item['data_source_id']}  {item['title']}")
    return 0


def _sample_job() -> Job:
    return Job(
        title="Junior Backend Engineer",
        company="QA Test Co",
        location="Remote",
        url="https://example.com/jobfinder-qa-smoke-test",
        source="qa-smoke-test",
        description="Entry level Python and SQL role. 0-2 years experience.",
        job_type="Full-time",
        posted_at=date.today().isoformat(),
    )


def _sample_ai() -> AIResult:
    return AIResult(
        score=88,
        eligible=True,
        summary="QA smoke test row created by the jobfinder CLI.",
        skills_matched=["python", "sql"],
        skills_missing=["docker"],
        job_type="Full-time",
        experience="0-2 years",
    )


def cmd_smoke_notion(args: argparse.Namespace, settings: Settings) -> int:
    notion = NotionSync(
        settings.notion_token,
        database_id=settings.notion_database_id,
        status=settings.notion_status,
    )
    page_id = None
    try:
        info = notion.check()
        print(f"resolved data source: {info['data_source_id']}")
        page_id = notion.create_page(_sample_job(), _sample_ai())
        print(f"created page: {page_id}")
        return 0
    finally:
        if page_id and not args.keep:
            try:
                notion.archive_page(page_id)
                print(f"archived test page: {page_id}")
            except Exception as exc:
                print(f"WARNING: could not archive {page_id}: {exc}")


def cmd_smoke_ollama(args: argparse.Namespace, settings: Settings) -> int:
    client = OllamaClient(settings.ollama_url, settings.ollama_model, settings.ollama_timeout)
    health = client.health()
    print(json.dumps(health, indent=2))
    if not health.get("ok") or not health.get("model_present"):
        return 1
    try:
        result = client.score_job(_sample_job(), settings.profile())
    except OllamaError as exc:
        print(f"FAIL: {exc}")
        return 1
    print(json.dumps(result.raw, indent=2))
    print(f"normalized: score={result.score} eligible={result.eligible} summary={result.summary!r}")
    return 0


def cmd_profile(args: argparse.Namespace, settings: Settings) -> int:
    if not settings.resume_text.strip():
        print(
            "No resume configured. Add resume.pdf / resume.txt / resume.md / "
            "resume.docx to the project root, or set RESUME_PATH.",
            file=sys.stderr,
        )
        return 2
    client = OllamaClient(settings.ollama_url, settings.ollama_model, settings.ollama_timeout)
    try:
        derived = client.extract_profile(settings.resume_text)
    except OllamaError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    effective = settings.profile(
        skills=derived.get("skills") or settings.user_skills,
        target_roles=derived.get("target_roles") or settings.target_roles,
        years_experience=derived.get("years_experience"),
    )
    effective["seniority"] = derived.get("seniority")
    # Do not echo the resume itself back to the terminal.
    effective.pop("resume", None)
    print(json.dumps({"derived": derived, "effective": effective}, indent=2))
    return 0


def cmd_init_db(args: argparse.Namespace, settings: Settings) -> int:
    db = Database(settings.db_path)
    print(f"initialized {settings.db_path} (counts={db.counts()})")
    db.close()
    return 0


def cmd_feeds(args: argparse.Namespace, settings: Settings) -> int:
    import requests

    feeds = load_feeds(settings.feeds_file)
    session = requests.Session()
    for feed in feeds:
        try:
            with session.get(feed.url, timeout=settings.http_timeout, stream=True) as response:
                response.raise_for_status()
                print(f"✓ {response.status_code} {feed.name}: {feed.url}")
        except Exception as exc:
            print(f"✗ {feed.name}: {type(exc).__name__}: {exc}")
    return 0


def cmd_sources(args: argparse.Namespace, settings: Settings) -> int:
    import requests

    all_items: list[SourceConfig] = []
    if settings.feeds_file.exists():
        all_items.extend(load_sources(settings.feeds_file, include_disabled=True))
    if (
        settings.sources_file is not None
        and settings.sources_file.exists()
        and settings.sources_file.resolve() != settings.feeds_file.resolve()
    ):
        all_items.extend(load_sources(settings.sources_file, include_disabled=True))

    if not all_items:
        print("No sources configured.")
        return 0

    session = requests.Session() if args.check else None
    for src in all_items:
        state = "enabled" if src.enabled else "disabled"
        target = src.identifier or src.url
        if not args.check or not src.enabled or session is None:
            print(f"- [{state}] ({src.kind}) {src.name}: {target}")
            continue
        jobs, err = fetch_source(
            session,
            src,
            timeout=settings.http_timeout,
            max_bytes=settings.max_feed_bytes,
        )
        if err:
            print(f"✗ ({src.kind}) {src.name}: {err.error}")
        else:
            print(f"✓ ({src.kind}) {src.name}: {len(jobs)} job(s)")
    return 0


def cmd_search(args: argparse.Namespace, settings: Settings) -> int:
    query_text = " ".join(args.query).strip()
    if not query_text:
        print("ERROR: search query cannot be empty", file=sys.stderr)
        return 2

    db = Database(settings.db_path)
    try:
        embed_model = args.embed_model if args.embed_model is not None else settings.ollama_embed_model
        ollama = (
            OllamaClient(settings.ollama_url, settings.ollama_model, settings.ollama_timeout)
            if (not args.no_semantic and embed_model and settings.ollama_url)
            else None
        )
        engine = SearchEngine(db, ollama=ollama, embed_model=embed_model)
        resp = engine.search(
            query_text,
            limit=args.limit,
            include_inactive=args.include_inactive,
            use_semantic=not args.no_semantic,
            min_score=args.min_score,
        )
        if args.json:
            payload = {
                "query": {
                    "raw": resp.query.raw_query,
                    "role_terms": resp.query.role_terms,
                    "skills": resp.query.skills,
                    "min_years": resp.query.min_years,
                    "max_years": resp.query.max_years,
                    "locations": resp.query.locations,
                    "countries": resp.query.countries,
                    "work_modes": resp.query.work_modes,
                    "seniority": resp.query.seniority,
                    "employment_types": resp.query.employment_types,
                },
                "used_semantic": resp.used_semantic,
                "total_evaluated": resp.total_evaluated,
                "results": [
                    {
                        "id": r.job.id,
                        "job_id": r.job.job_id,
                        "score": r.score,
                        "title": r.job.title,
                        "company": r.job.company,
                        "location": r.job.location,
                        "country": r.job.country,
                        "work_mode": r.job.work_mode,
                        "experience_level": r.job.experience_level,
                        "employment_type": r.job.employment_type,
                        "required_skills": r.job.required_skills,
                        "url": r.job.original_url or r.job.url,
                        "match_reasons": r.match_reasons,
                        "score_breakdown": r.score_breakdown,
                    }
                    for r in resp.results
                ],
            }
            print(json.dumps(payload, indent=2))
            return 0

        print(
            f"Parsed filters: roles={resp.query.role_terms} skills={resp.query.skills} "
            f"countries={resp.query.countries} work_modes={resp.query.work_modes} "
            f"seniority={resp.query.seniority} max_years={resp.query.max_years}"
        )
        if not resp.results:
            print("No matching jobs found.")
            return 0
        for idx, res in enumerate(resp.results, start=1):
            j = res.job
            print(
                f"{idx}. [{res.score:5.1f}] {j.title} @ {j.company or 'Unknown'} "
                f"[{j.location or 'Unspecified'} | {j.work_mode or 'unknown'}]"
            )
            print(f"   Why: {'; '.join(res.match_reasons) or 'text relevance'}")
            print(f"   URL: {j.original_url or j.url}")
        return 0
    finally:
        db.close()


def cmd_reindex(args: argparse.Namespace, settings: Settings) -> int:
    db = Database(settings.db_path)
    try:
        db.rebuild_fts()
        msg = f"rebuilt FTS5 index for {settings.db_path}"
        embed_model = args.embed_model if args.embed_model is not None else settings.ollama_embed_model
        if embed_model:
            ollama = OllamaClient(
                settings.ollama_url, settings.ollama_model, settings.ollama_timeout
            )
            count = index_job_embeddings(db, ollama, embed_model, limit=args.limit)
            msg += f"; indexed {count} embedding(s) ({embed_model})"
        print(msg)
        return 0
    finally:
        db.close()


# ----------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="jobfinder", description="AI Job Finder")
    parser.add_argument("--log-level", default=None, help="DEBUG/INFO/WARNING/ERROR")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("check", help="validate config, SQLite, feeds, Ollama and Notion")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("run", help="run one fetch/filter/score/sync cycle")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("retry", help="retry scoring and failed Notion syncs")
    p.add_argument("--limit", type=int, default=100)
    p.set_defaults(func=cmd_retry)

    p = sub.add_parser("schedule", help="run the cron scheduler in the foreground")
    p.set_defaults(func=cmd_schedule)

    p = sub.add_parser("list", help="list stored jobs")
    p.add_argument("--status", default=None)
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("schema", help="print the resolved Notion schema")
    p.set_defaults(func=cmd_schema)

    p = sub.add_parser("discover", help="list Notion data sources visible to the token")
    p.set_defaults(func=cmd_discover)

    p = sub.add_parser("smoke-notion", help="create and archive a live Notion test row")
    p.add_argument("--keep", action="store_true", help="do not archive the test row")
    p.set_defaults(func=cmd_smoke_notion)

    p = sub.add_parser("smoke-ollama", help="run one live Ollama scoring call")
    p.set_defaults(func=cmd_smoke_ollama)

    p = sub.add_parser("profile", help="derive skills and target roles from the resume")
    p.set_defaults(func=cmd_profile)

    p = sub.add_parser("init-db", help="create/migrate the SQLite database")
    p.set_defaults(func=cmd_init_db)

    p = sub.add_parser("feeds", help="check feed reachability")
    p.set_defaults(func=cmd_feeds)

    p = sub.add_parser("sources", help="list or test all configured RSS and ATS sources")
    p.add_argument("--check", action="store_true", help="fetch enabled sources to verify reachability")
    p.set_defaults(func=cmd_sources)

    p = sub.add_parser("search", help="job-aware natural-language search over stored jobs")
    p.add_argument("query", nargs="+", help="natural-language or keyword search query")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--min-score", type=float, default=0.0)
    p.add_argument("--include-inactive", action="store_true")
    p.add_argument("--no-semantic", action="store_true")
    p.add_argument("--embed-model", default=None)
    p.add_argument("--json", action="store_true", help="emit structured JSON results")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("reindex", help="rebuild FTS5 index and optionally generate Ollama embeddings")
    p.add_argument("--limit", type=int, default=200)
    p.add_argument("--embed-model", default=None)
    p.set_defaults(func=cmd_reindex)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    level = args.log_level or settings.log_level
    setup_logging(level)

    try:
        return int(args.func(args, settings))
    except (NotionError, OllamaError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
