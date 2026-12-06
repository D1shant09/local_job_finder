# AI Job Finder

An automated job-discovery pipeline: pull jobs from RSS feeds, filter them with
explainable rules, score them with a local Ollama model, and sync the best
matches into a Notion database.

```
RSS feeds ──► SQLite dedupe ──► eligibility rules ──► Ollama JSON scoring ──► Notion
```

## Features

- **RSS/Atom ingestion** with per-feed error isolation and download size limits
- **Deterministic eligibility rules** for seniority, experience, location, age
  and blocked companies — every rejection has a reason
- **Local AI scoring** through Ollama with a strict JSON schema and robust
  parsing (code fences, prose, 0–1 score scales)
- **Notion sync** using the current data-source API, with schema-driven payloads
- **SQLite persistence** with WAL, unique dedupe indexes and a run audit log
- **Automatic recovery** for failed Notion syncs (exponential backoff) and
  Ollama outages
- **Timezone-aware scheduler** with overlap protection and misfire tolerance
- **No cloud AI required** — everything runs against your local model

## Architecture

| Layer | Module | Responsibility |
| --- | --- | --- |
| Ingestion | `jobfinder/sources.py` | Fetch and parse RSS/Atom feeds |
| Normalization | `jobfinder/normalize.py` | Canonical URLs, fingerprints, dates, HTML cleanup |
| Persistence | `jobfinder/db.py` | SQLite storage, dedupe, status lifecycle, retries |
| Filtering | `jobfinder/eligibility.py` | Hard eligibility rules |
| Scoring | `jobfinder/ollama_client.py` | Ollama chat calls and JSON parsing |
| Sync | `jobfinder/notion_sync.py` | Schema-aware Notion page creation |
| Orchestration | `jobfinder/pipeline.py` | End-to-end run and recovery |
| Scheduling | `jobfinder/scheduler.py` | Cron scheduling in an IANA timezone |
| Interface | `jobfinder/cli.py` | Command-line entry points |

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

Pull the default model (or choose another and set `OLLAMA_MODEL`):

```bash
ollama pull qwen2.5:7b
```

Create your configuration:

```bash
cp .env.example .env
```

Then edit `.env`. The minimum required values are:

```dotenv
NOTION_TOKEN=ntn_...
NOTION_DATABASE_ID=your-database-or-data-source-id

OLLAMA_URL=http://localhost:11434
OLLAMA_MODEL=qwen2.5:7b
```

`NOTION_DATABASE_ID` accepts either a database ID or a data-source ID; both are
resolved automatically.

### Notion setup

1. Create an internal integration in Notion and copy its token.
2. Open your Jobs database → `•••` → **Connections** → add the integration.
3. Make sure the database has the expected properties (see
   [Notion properties](#notion-properties)).
4. Run `python -m jobfinder discover` to list data sources visible to the token,
   or `python -m jobfinder check` to validate the configured one.

## Usage

```bash
# Validate config, SQLite, feeds, Ollama and the Notion schema
python -m jobfinder check

# Safe first run: score jobs but do not write to Notion
DRY_RUN=true python -m jobfinder run

# Real single run
python -m jobfinder run

# Foreground scheduler (09:00 Asia/Kolkata by default)
python -m jobfinder schedule
```

Run the scheduler in the background:

```bash
mkdir -p logs
nohup python -m jobfinder schedule >> logs/scheduler.log 2>&1 &
```

Equivalent Make targets:

```bash
make check      # validate everything
make dry-run    # score without syncing
make run        # one full cycle
make schedule   # foreground scheduler
make test       # run the test suite
```

## CLI reference

| Command | Purpose |
| --- | --- |
| `check` | Validate config, DB, feeds, Ollama model and Notion schema |
| `run` | One fetch → dedupe → filter → score → sync cycle |
| `retry` | Re-score pending jobs and retry failed Notion syncs |
| `schedule` | Start the cron scheduler in the foreground |
| `list [--status] [--limit]` | Inspect stored jobs |
| `schema` | Print the resolved Notion property names and types |
| `discover` | List Notion data sources visible to the token |
| `smoke-ollama` | Health-check Ollama and run one real scoring call |
| `smoke-notion` | Create and archive a live Notion test row |
| `init-db` | Create or migrate the SQLite database |
| `feeds` | Check feed reachability |

## Configuration

All settings can be provided through `.env` or process environment variables.

| Variable | Default | Description |
| --- | --- | --- |
| `NOTION_TOKEN` | — | Notion integration token (required) |
| `NOTION_DATABASE_ID` | — | Database or data-source ID (required) |
| `OLLAMA_URL` | `http://localhost:11434` | Ollama base URL |
| `OLLAMA_MODEL` | `qwen2.5:7b` | Model used for scoring |
| `OLLAMA_TIMEOUT` | `180` | Per-request timeout in seconds |
| `DB_PATH` | `jobfinder.db` | SQLite database path |
| `FEEDS_FILE` | `config/feeds.json` | Feed definitions |
| `MAX_JOBS_PER_RUN` | `200` | Total jobs processed per run, shared across feeds |
| `MAX_AGE_DAYS` | `30` | Reject jobs older than this |
| `MAX_YEARS_EXPERIENCE` | `2` | Reject roles requiring more experience |
| `MIN_MATCH_SCORE` | `70` | Minimum AI score to sync |
| `SYNC_MAX_ATTEMPTS` | `50` | Maximum Notion retry attempts |
| `ALLOWED_LOCATIONS` | `remote,india` | Comma-separated accepted locations |
| `BLOCKED_COMPANIES` | — | Comma-separated company blocklist |
| `TITLE_BLOCKLIST` | common senior titles | Comma-separated seniority keywords |
| `USER_SKILLS` | `python,sql,…` | Skills sent to the scoring prompt |
| `TARGET_ROLES` | `software engineer,…` | Target roles sent to the scoring prompt |
| `NOTION_STATUS` | `Not started` | Status applied to new Notion rows |
| `SCHEDULE_TIMEZONE` | `Asia/Kolkata` | IANA timezone for the scheduler |
| `SCHEDULE_CRON` | `0 9 * * *` | Crontab expression |
| `RUN_ON_START` | `false` | Run once immediately when the scheduler starts |
| `DRY_RUN` | `false` | Score without writing to Notion |
| `LOG_LEVEL` | `INFO` | Logging verbosity |

## How it works

### Duplicate handling

A job's identity is `sha256(normalized company | title | location)`. URLs are
canonicalized first: tracking parameters, fragments, default ports and trailing
slashes are removed. SQLite enforces unique indexes on both the fingerprint and
the canonical URL.

Duplicates only refresh `last_seen` and fill blank fields; they are never
re-scored or re-synced. Before creating a Notion page during a retry, the app
looks up the existing row by `Apply URL`, so a crash between page creation and
the local DB update cannot create a second row.

### Eligibility

Jobs must pass these hard rules before the model is consulted:

- Blocked seniority words (`senior`, `staff`, `principal`, `manager`, …), unless
  the title is explicitly entry-level (`junior`, `intern`, `graduate`, …)
- Stated experience above `MAX_YEARS_EXPERIENCE` (ranges use the lower bound)
- Jobs older than `MAX_AGE_DAYS`
- Locations outside `ALLOWED_LOCATIONS` (unknown locations are permissive)
- Blocked companies

Only then does Ollama assign a 0–100 score. A job is synced when the score is at
least `MIN_MATCH_SCORE`. Rejections store a human-readable reason.

### Ollama

The client calls `/api/chat` with `format: "json"`, `temperature: 0`, a fixed
seed and an explicit JSON schema. Parsing tolerates code fences and prose around
the object, handles braces inside strings, clamps scores, and normalizes 0–1
scores to 0–100.

Connection errors are retried. Jobs that cannot be scored are parked as
`ai_failed` and picked up automatically on the next run instead of stopping the
pipeline.

### Notion properties

Payloads are built from the live schema, so property order, extra spaces and
renames are handled automatically. The canonical mapping is:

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

Text values are chunked below Notion's 2,000-character limit. Select/status
values are validated against the schema; unknown statuses fall back to the
first configured option.

### SQLite and recovery

The database uses WAL mode, parameterized queries, unique indexes and a `runs`
audit table.

Jobs move through `new → scored → synced`, with `rejected`, `ai_failed` and
`sync_failed` as terminal or parked states. Failed syncs record an attempt count
and a `next_retry_at` timestamp with exponential backoff capped at six hours.

Every run first retries due syncs and re-scores jobs left pending by an Ollama
outage. The `retry` command does the same on demand.

### Scheduler

APScheduler runs with an explicit IANA timezone, `max_instances=1` (no overlap),
`coalesce=True` (no pile-up after downtime) and a one-hour misfire grace window.
Set `RUN_ON_START=true` to add an immediate startup run.

## Testing

```bash
python -m unittest discover -s tests -t . -v
```

The suite covers URL and fingerprint normalization, dedupe, eligibility edge
cases, SQLite lifecycle and backoff, Notion payload types, Ollama JSON
extraction and retries, feed parsing, pipeline orchestration/recovery, config
validation and scheduler timezone math.

Optional live checks against your own services:

```bash
python -m jobfinder smoke-ollama   # real model call
python -m jobfinder smoke-notion   # creates and archives a test row
```

## Project structure

```
JobFinder/
├── config/
│   └── feeds.json
├── jobfinder/
│   ├── cli.py
│   ├── config.py
│   ├── db.py
│   ├── eligibility.py
│   ├── models.py
│   ├── normalize.py
│   ├── notion_sync.py
│   ├── ollama_client.py
│   ├── pipeline.py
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
| Notion 404 / “Could not find database” | Share the database with the integration (`•••` → Connections) and verify `NOTION_DATABASE_ID`; run `python -m jobfinder discover` |
| `model ... is not available` | `ollama pull qwen2.5:7b`, or set `OLLAMA_MODEL` to a model from `ollama list` |
| Ollama connection refused | Start the daemon: `ollama serve` |
| Nothing is synced | Check `python -m jobfinder list`; lower `MIN_MATCH_SCORE`, widen `ALLOWED_LOCATIONS`, or run `python -m jobfinder retry` |
| Scheduler timezone wrong | Use an IANA name such as `Asia/Kolkata`, not `IST` |

## Security

- Never commit `.env`. It is excluded by `.gitignore`; keep it readable only by
  your user (`chmod 600 .env`).
- Use a Notion integration token with access only to the required database.
- Rotate the token if it is ever exposed.
- Logs mask the token, SQL queries are parameterized, feed downloads are size
  capped, and URLs are scheme-validated before reaching Notion.
