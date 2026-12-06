# AI Job Finder

An automated, local-first job-discovery and search pipeline. Pull postings directly from company ATS boards (Greenhouse, Lever, Ashby, Workday) and RSS/Atom feeds, normalize them into a unified deduplicated schema, filter with deterministic eligibility rules, score fit with a local Ollama model, search locally with natural language, and sync top matches to Notion.

```
RSS/Atom + ATS APIs ──► Normalize & 4-tier Dedupe (SQLite + FTS5)
                                  │
                    ┌─────────────┴─────────────┐
                    ▼                           ▼
         Eligibility + Ollama Scoring     Job-Aware Search CLI
                    │                    (NL Parser + FTS5 + Embeddings)
                    ▼
               Notion Sync
```

## Features

- **Direct ATS & RSS/Atom ingestion** — modular connectors for **Greenhouse**, **Lever**, **Ashby**, **Workday (CXS)**, and **RSS/Atom** feeds with per-source error isolation, `429 Retry-After` backoff, download size caps, and automatic `is_active` tracking for closed ATS postings.
- **Unified job schema & deterministic normalization** — extracts `job_id`, `country`, `work_mode` (`remote`/`hybrid`/`onsite`), `employment_type`, `experience_level` (including Indian `SDE-1/2/3`, `GET`, and grade-blind phrases), `required_skills`, salary range/currency, `original_url`, `application_url`, and `posted_date`.
- **4-tier deduplication** — deduplicates via (1) canonical URL, (2) source-scoped external ATS ID, (3) guarded fingerprint matching (distinct vacancies sharing title & company are **not** falsely merged), and (4) similarity-based `duplicate_candidates` flagging.
- **Job-aware natural-language search** — converts queries like *"entry-level Python developer jobs in India, remote or hybrid, less than 2 years"* into structured filters, SQLite FTS5 BM25 ranking, optional Ollama vector embeddings (`/api/embed`), and per-result match explanations.
- **Deterministic eligibility filtering** — enforces seniority blocklists, experience ceilings, `MAX_AGE_DAYS`, `ALLOWED_LOCATIONS`, `STRICT_LOCATION` (blocking blank-location and foreign-country remote postings), and `BLOCKED_COMPANIES`.
- **Resume-derived profile & local AI scoring** — Ollama derives skills and target roles from your resume (cached in SQLite) and scores jobs (`0–100`) with strict JSON parsing.
- **Notion sync with automatic recovery** — schema-driven payload builder using the Notion data-source API, with exponential-backoff retries for Notion and Ollama outages.
- **Security hardening** — SSRF & redirect validation (`http`/`https` public IPs only), Workday `externalPath` traversal checks, prompt-injection delimiters, and URL redaction in AI summaries.
- **Timezone-aware scheduler** — APScheduler cron runner with overlap protection and misfire tolerance.

## Architecture

| Layer | Module | Responsibility |
| --- | --- | --- |
| Connectors | `jobfinder/connectors/` | Greenhouse, Lever, Ashby, Workday, and RSS adapters + SSRF-safe HTTP retries |
| Feeds | `jobfinder/sources.py` | RSS/Atom parsing and `SourceConfig` compatibility exports |
| Domain Models | `jobfinder/models.py` | Unified `Job`, `AIResult`, `Decision`, and `RunStats` dataclasses |
| Normalization | `jobfinder/normalize.py` | Safe URL canonicalization, fingerprints, skills, salary, country, work mode, seniority |
| Persistence | `jobfinder/db.py` | SQLite WAL storage, schema migrations (`v1 → v3`), 4-tier dedupe, FTS5, embeddings |
| Filtering | `jobfinder/eligibility.py` | Deterministic eligibility gate (`STRICT_LOCATION`, seniority, experience, age) |
| AI Client | `jobfinder/ollama_client.py` | Prompt-delimited `/api/chat` scoring, profile extraction, and `/api/embed` vectors |
| Search | `jobfinder/search/` | Natural-language query parser, hybrid ranker, cosine similarity, match reasons |
| Sync | `jobfinder/notion_sync.py` | Schema-aware Notion page creation and duplicate lookup |
| Orchestration | `jobfinder/pipeline.py` | End-to-end fetch → normalize → dedupe → filter → score → embed → sync |
| Scheduling | `jobfinder/scheduler.py` | Cron scheduling in an IANA timezone |
| Interface | `jobfinder/cli.py` | CLI commands (`run`, `search`, `sources`, `reindex`, `check`, `schedule`, etc.) |

## Requirements

- Python 3.10+
- [Ollama](https://ollama.com/) running locally
- A Notion integration with access to a Jobs database

## Installation

```bash
git clone https://github.com/D1shant09/local_job_finder.git
cd JobFinder
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

Pull the default scoring model (and optionally an embedding model for semantic search):

```bash
ollama pull qwen2.5:7b
ollama pull nomic-embed-text   # optional, for semantic search
```

Create your configuration:

```bash
cp .env.example .env
```

Edit `.env` with your Notion credentials and Ollama settings:

```dotenv
NOTION_TOKEN=ntn_...
NOTION_DATABASE_ID=your-database-or-data-source-id

OLLAMA_URL=http://localhost:11434
OLLAMA_MODEL=qwen2.5:7b
# Optional: enable semantic search vectors
# OLLAMA_EMBED_MODEL=nomic-embed-text
```

`NOTION_DATABASE_ID` accepts either a database ID or a data-source ID; both are resolved automatically.

### Quick preset for Fresher / India-focused runs

To restrict automated Notion syncing to entry-level roles in India or explicit worldwide remote positions:

```dotenv
MAX_YEARS_EXPERIENCE=1
ALLOWED_LOCATIONS=remote,india
STRICT_LOCATION=true
MAX_JOBS_PER_RUN=200
PROFILE_MODE=merge
TARGET_ROLES=fresher software engineer,junior software engineer,entry level developer,graduate engineer trainee,software engineer intern
```

### Configuring Direct ATS Sources (`config/sources.json`)

Direct company boards are configured in [config/sources.json](config/sources.json) (no API keys required) alongside RSS feeds in [config/feeds.json](config/feeds.json):

```json
{
  "sources": [
    {
      "name": "Greenhouse — HackerRank",
      "kind": "greenhouse",
      "identifier": "hackerrank",
      "company": "HackerRank",
      "enabled": true
    },
    {
      "name": "Ashby — Sardine",
      "kind": "ashby",
      "identifier": "sardine",
      "company": "Sardine",
      "enabled": true,
      "options": { "include_compensation": true }
    },
    {
      "name": "Lever — Example",
      "kind": "lever",
      "identifier": "example",
      "company": "Example",
      "enabled": false,
      "options": { "region": "us" }
    },
    {
      "name": "Workday — Example",
      "kind": "workday",
      "url": "https://example.wd5.myworkdayjobs.com/en-US/External",
      "company": "Example",
      "enabled": false,
      "options": { "fetch_details": true, "max_pages": 3, "page_size": 20 }
    }
  ]
}
```

### Resume (optional but recommended)

Drop your resume in the project root as `resume.pdf`, `resume.txt`, `resume.md`, or `resume.docx` (auto-detected), or set `RESUME_PATH=/path/to/resume.pdf` in `.env`.

`PROFILE_MODE` controls how skills and target roles are built:

| Value | Behaviour |
| --- | --- |
| `resume` | Use skills/roles derived from the resume (falls back to `.env` if unavailable) |
| `merge` | Combine resume-derived skills/roles with `USER_SKILLS`/`TARGET_ROLES` |
| `env` | Ignore the resume and use `USER_SKILLS`/`TARGET_ROLES` only |

### Notion setup

1. Create an internal integration in Notion and copy its token.
2. Open your Jobs database → `•••` → **Connections** → add the integration.
3. Ensure the database includes the expected properties (see [Notion properties](#notion-properties)).
4. Run `python -m jobfinder discover` or `python -m jobfinder check` to validate access.

## Usage

```bash
# Validate config, SQLite, sources, resume, Ollama, and Notion schema
python -m jobfinder check

# Inspect and verify live reachability of all RSS + ATS sources
python -m jobfinder sources --check

# Safe first run (scores jobs without writing to Notion)
DRY_RUN=true python -m jobfinder run

# Full pipeline run
python -m jobfinder run

# Natural-language search over stored jobs
python -m jobfinder search "entry-level Python developer jobs in India, remote or hybrid, less than 2 years"

# JSON output for scripting
python -m jobfinder search --json "fresher backend engineer 0-1 years"

# Rebuild FTS5 index (and generate embeddings if OLLAMA_EMBED_MODEL is set)
python -m jobfinder reindex

# Foreground cron scheduler (09:00 Asia/Kolkata by default)
python -m jobfinder schedule
```

Run the scheduler in the background:

```bash
mkdir -p logs
nohup python -m jobfinder schedule >> logs/scheduler.log 2>&1 &
```

Make targets:

```bash
make check      # validate everything
make sources    # list configured RSS and ATS sources
make dry-run    # score without syncing
make run        # one full cycle
make reindex    # rebuild FTS5 / embeddings
make schedule   # foreground scheduler
make profile    # derive skills/roles from your resume
make test       # run the unit & integration test suite
```

## CLI reference

| Command | Purpose |
| --- | --- |
| `check` | Validate config, SQLite, feeds/sources, resume, Ollama model, and Notion schema |
| `run` | One fetch → normalize → dedupe → filter → score → embed → sync cycle |
| `retry [--limit]` | Re-score pending jobs and retry failed Notion syncs |
| `schedule` | Start the cron scheduler in the foreground |
| `search "<query>" [flags]` | Job-aware NL search (`--limit`, `--min-score`, `--include-inactive`, `--no-semantic`, `--embed-model`, `--json`) |
| `sources [--check]` | List configured RSS/ATS sources or test live reachability |
| `reindex [--limit] [--embed-model]` | Rebuild SQLite FTS5 index and backfill Ollama embeddings |
| `list [--status] [--limit]` | Inspect stored jobs |
| `schema` | Print the resolved Notion property names and types |
| `discover` | List Notion data sources visible to the token |
| `smoke-ollama` | Health-check Ollama and run one real scoring call |
| `profile` | Derive skills and target roles from the configured resume |
| `smoke-notion [--keep]` | Create and archive a live Notion test row |
| `init-db` | Create or migrate the SQLite database |
| `feeds` | Check RSS/Atom feed reachability |

## Configuration

All settings can be set via `.env` or process environment variables:

| Variable | Default | Description |
| --- | --- | --- |
| `NOTION_TOKEN` | — | Notion integration token (required) |
| `NOTION_DATABASE_ID` | — | Database or data-source ID (required) |
| `OLLAMA_URL` | `http://localhost:11434` | Ollama base URL |
| `OLLAMA_MODEL` | `qwen2.5:7b` | Model used for scoring and profile extraction |
| `OLLAMA_EMBED_MODEL` | — | Optional Ollama embedding model for semantic search (e.g., `nomic-embed-text`) |
| `OLLAMA_TIMEOUT` | `180` | Per-request timeout in seconds |
| `DB_PATH` | `jobfinder.db` | SQLite database path |
| `FEEDS_FILE` | `config/feeds.json` | RSS/Atom feed definitions |
| `SOURCES_FILE` | `config/sources.json` | Direct ATS source definitions |
| `RESUME_PATH` | auto-detect | Resume file (PDF, TXT, MD, or DOCX) |
| `PROFILE_MODE` | `resume` | `resume`, `merge`, or `env` |
| `MAX_JOBS_PER_RUN` | `200` | Total jobs processed per run, shared across enabled sources |
| `MAX_AGE_DAYS` | `30` | Reject jobs older than this |
| `MAX_YEARS_EXPERIENCE` | `2` | Reject roles requiring more experience |
| `MIN_MATCH_SCORE` | `70` | Minimum AI score to sync |
| `SYNC_MAX_ATTEMPTS` | `50` | Maximum Notion retry attempts |
| `ALLOWED_LOCATIONS` | `remote,india` | Comma-separated accepted locations |
| `STRICT_LOCATION` | `false` | Reject blank-location postings and remote roles with no allowed region or worldwide indicator |
| `BLOCKED_COMPANIES` | — | Comma-separated company blocklist |
| `TITLE_BLOCKLIST` | common senior titles | Comma-separated seniority keywords |
| `USER_SKILLS` | `python,sql,…` | Fallback/merged skills for scoring |
| `TARGET_ROLES` | `software engineer,…` | Fallback/merged target roles for scoring |
| `NOTION_STATUS` | `Not started` | Status applied to new Notion rows |
| `SCHEDULE_TIMEZONE` | `Asia/Kolkata` | IANA timezone for the scheduler |
| `SCHEDULE_CRON` | `0 9 * * *` | Crontab expression |
| `RUN_ON_START` | `false` | Run once immediately when the scheduler starts |
| `HTTP_TIMEOUT` | `20` | HTTP request timeout in seconds |
| `DRY_RUN` | `false` | Score without writing to Notion |
| `LOG_LEVEL` | `INFO` | Logging verbosity |

## How it works

### Deduplication & Vacancy Isolation

Jobs are deduplicated across four tiers in [db.py](file:///home/aizard/Documents/JobFinder/jobfinder/db.py):

1. **Canonical URL match** (`jobs.url`, stripped of tracking params, fragments, and trailing slashes while keeping `original_url`).
2. **External ATS ID match** scoped by `(source_type, company, external_id)` or `(source, external_id)`.
3. **Guarded normalized fingerprint** (`company | title | location`) — prevents false merges when two genuinely separate vacancies at the same company have distinct ATS `external_id`s or substantially different descriptions.
4. **Similarity candidate flagging** — records cross-board near-duplicates in `duplicate_candidates` without dropping data.

When a direct ATS source runs, postings absent from the live board are marked `is_active = 0` (and stale RSS mirrors will not reactivate them).

### Eligibility

Before consulting Ollama, [eligibility.py](file:///home/aizard/Documents/JobFinder/jobfinder/eligibility.py) enforces:

- Title blocklist (`senior`, `staff`, `principal`, `manager`, …), ignoring grade-blind phrases like `Member of Technical Staff` and allowing explicit entry-level titles (`junior`, `intern`, `graduate`, …) unless paired with senior markers.
- Minimum stated years of experience `<= MAX_YEARS_EXPERIENCE`.
- Posting age `<= MAX_AGE_DAYS`.
- Location rules: always rejects remote roles tied to an unallowed country (e.g., `London (Remote)`, `Remote, U.S. Various Locations`), and with `STRICT_LOCATION=true` also rejects blank-location and region-unspecified remote roles.
- Company blocklist.

### Search Engine

[search/engine.py](file:///home/aizard/Documents/JobFinder/jobfinder/search/engine.py) parses natural-language queries via [search/query_parser.py](file:///home/aizard/Documents/JobFinder/jobfinder/search/query_parser.py) into role terms, skills, experience range, countries/locations, work modes, seniority, and employment types. It combines hard structured filters, SQLite FTS5 BM25 scores (`jobs_fts`), skill/title overlap, and optional Ollama cosine similarity (`job_embeddings`), returning scores (`0–100`) and human-readable `match_reasons`.

### Ollama & Security

- Prompt inputs from external job postings and resumes are wrapped in `<untrusted_job_data>` / `<untrusted_resume_data>` delimiters, and raw URLs in returned summaries are redacted before Notion sync.
- Connector and RSS HTTP clients validate public `http`/`https` targets, block loopback/private/link-local IPs, and inspect every redirect hop.

### Notion properties

Payloads are built dynamically from the live database schema:

| Value | Default property | Type |
| --- | --- | --- |
| Title | `Job Title` | title |
| Company | `Company` | rich_text |
| Apply URL | `Apply URL` | url |
| Source | `Source` | rich_text |
| Posted date | `Data Found` | date |
| Job type | `Job Type` | select |
| Location | `Location` | select |
| Experience | `Experience` | rich_text |
| Match score | `Match Score` | number |
| AI summary | `AI Summary` | rich_text |
| Matched skills | `Skills Matched` | rich_text |
| Missing skills | `Skills Missing` | rich_text |
| Status | `Status ` | status |

### SQLite & Migrations

The database runs in WAL mode and automatically migrates `user_version` (`v1 → v2 → v3`) in-place, preserving existing records while adding unified columns, `duplicate_candidates`, `jobs_fts` (with sync triggers), and `job_embeddings`.

## Testing

```bash
./venv/bin/python -m unittest discover -s tests -t . -v
```

The 115-test suite covers config validation, all ATS & RSS connectors, unified schema normalization, 4-tier deduplication and schema migrations, eligibility and strict-location rules, NL query parsing, FTS5 and semantic search, SSRF/URI/prompt-injection security checks, Notion payload construction, Ollama parsing/retries, resume extraction, scheduler timezone handling, and end-to-end pipeline/CLI integration.

## Project structure

```
JobFinder/
├── config/
│   ├── feeds.json
│   └── sources.json
├── jobfinder/
│   ├── connectors/
│   │   ├── ashby.py
│   │   ├── base.py
│   │   ├── greenhouse.py
│   │   ├── lever.py
│   │   ├── registry.py
│   │   ├── rss.py
│   │   └── workday.py
│   ├── search/
│   │   ├── embeddings.py
│   │   ├── engine.py
│   │   └── query_parser.py
│   ├── cli.py
│   ├── config.py
│   ├── db.py
│   ├── eligibility.py
│   ├── models.py
│   ├── normalize.py
│   ├── notion_sync.py
│   ├── ollama_client.py
│   ├── pipeline.py
│   ├── resume.py
│   ├── scheduler.py
│   └── sources.py
├── tests/
├── .env.example
├── .gitignore
├── Makefile
├── README.md
└── requirements.txt
```

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| Jobs outside India appearing in Notion | Set `STRICT_LOCATION=true` in `.env` and keep `ALLOWED_LOCATIONS=remote,india` (or `india` only) |
| Few jobs processed per run | Increase `MAX_JOBS_PER_RUN` in `.env` (budget is shared evenly across all enabled sources) |
| Notion 404 / “Could not find database” | Share the database with the integration (`•••` → Connections) and verify `NOTION_DATABASE_ID`; run `python -m jobfinder discover` |
| `model ... is not available` | `ollama pull qwen2.5:7b`, or set `OLLAMA_MODEL` to a model from `ollama list` |
| Ollama connection refused | Start the daemon: `ollama serve` |
| Nothing is synced | Check `python -m jobfinder list`; lower `MIN_MATCH_SCORE`, check `python -m jobfinder search "..."`, or run `python -m jobfinder retry` |
| Scheduler timezone wrong | Use an IANA name such as `Asia/Kolkata`, not `IST` |
