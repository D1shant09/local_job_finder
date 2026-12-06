# AI Job Finder

Fetches jobs from RSS feeds, filters them deterministically, scores them with a
local Ollama model, and writes the good matches into a Notion database.

```
RSS feeds ──► SQLite dedupe ──► eligibility rules ──► Ollama JSON scoring ──► Notion
```

## ⚠️ Important note about this project

When this review started, `/home/aizard/Documents/JobFinder` contained **only
`.env` and `venv/` — no source code, tests, README, or git repository**. There
was nothing to review or run.

The application described below was **reconstructed from the environment**
(the installed dependencies and the real Notion schema) and then reviewed and
tested. Do not assume a previous implementation exists elsewhere.

## Requirements

- Linux, Python 3.10+ (venv here uses 3.14.10)
- Ollama running locally with the configured model (`qwen2.5:7b` is installed)
- A Notion integration token whose integration has access to the Jobs database

## Setup

The virtualenv is already provisioned. To recreate it from scratch:

```bash
cd /home/aizard/Documents/JobFinder
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

Configure `.env` (a template is in `.env.example`). The current file points at
the real database and model:

```dotenv
NOTION_TOKEN=ntn_...
NOTION_DATABASE_ID=42efebc8-47e0-80ae-91ef-c2e86b34b4b2
OLLAMA_URL=http://localhost:11434
OLLAMA_MODEL=qwen2.5:7b
SCHEDULE_TIMEZONE=Asia/Kolkata
SCHEDULE_CRON=0 9 * * *
```

`NOTION_DATABASE_ID` accepts either a database ID or a data-source ID; both are
resolved automatically.

## Launch commands

```bash
cd /home/aizard/Documents/JobFinder

# 1. Validate everything (config, SQLite, feeds, Ollama, Notion schema)
./venv/bin/python -m jobfinder check

# 2. Safe first run: score jobs but do not write to Notion
DRY_RUN=true ./venv/bin/python -m jobfinder run

# 3. Real single run
./venv/bin/python -m jobfinder run

# 4. Run the timezone-aware scheduler in the foreground
./venv/bin/python -m jobfinder schedule
```

Background scheduler:

```bash
cd /home/aizard/Documents/JobFinder
mkdir -p logs
nohup ./venv/bin/python -m jobfinder schedule >> logs/scheduler.log 2>&1 &
```

Equivalent Make targets: `make check`, `make dry-run`, `make run`,
`make schedule`, `make test`.

## CLI reference

| Command | Purpose |
| --- | --- |
| `check` | Validate config, DB, feeds, Ollama model and Notion schema |
| `run` | One fetch → dedupe → filter → score → sync cycle |
| `retry` | Re-score `ai_failed`/`new` jobs and retry failed Notion syncs |
| `schedule` | Start the cron scheduler (foreground) |
| `list [--status] [--limit]` | Inspect stored jobs |
| `schema` | Print the resolved Notion property names and types |
| `discover` | List Notion data sources visible to the token |
| `smoke-ollama` | Live model health check + one real scoring call |
| `smoke-notion` | Create and archive a live Notion test row |
| `init-db` | Create/migrate the SQLite database |
| `feeds` | Check feed reachability |

## How it works

### Duplicate handling
A job's identity is `sha256(normalized company | title | location)`. URLs are
canonicalized first (tracking parameters, fragments, default ports and trailing
slashes removed). SQLite enforces unique indexes on both fingerprint and URL.
Duplicates only refresh `last_seen` and fill blank fields; they are never
re-scored or re-synced. On Notion retries, the page is looked up by `Apply URL`
before creating, so a crash between page creation and the DB update does not
create a second row.

### Eligibility (deterministic, explainable)
Jobs must pass hard rules before the model is consulted:

- blocked seniority words (`senior`, `staff`, `principal`, `manager`, …),
  unless explicitly entry-level (`junior`, `intern`, `graduate`, …)
- stated experience above `MAX_YEARS_EXPERIENCE` (ranges use the lower bound;
  “company history of 5–10 years” is not treated as a requirement)
- jobs older than `MAX_AGE_DAYS`
- locations outside `ALLOWED_LOCATIONS` (unknown locations are permissive)
- blocked companies

Only then does Ollama assign a 0–100 score. A job is synced when the score is at
least `MIN_MATCH_SCORE`. Rejections store a human-readable reason.

### Ollama
Uses `/api/chat` with `format: "json"`, `temperature: 0`, a fixed seed and a
strict JSON schema. Parsing tolerates code fences and prose around the object,
handles braces inside strings, clamps scores and normalizes 0–1 scores. Model
connection errors are retried; jobs are parked as `ai_failed` and retried later
instead of crashing the run.

### Notion
Uses `notion-client` 3.1.0 / Notion-Version `2025-09-03`, i.e. the **data-source
API**. `databases.query()` no longer exists in this version; queries go through
`data_sources.query()` and pages are created with a `data_source_id` parent.
Payloads are built from the live schema, so the real database's `"Status "`
property (trailing space) and `"Data Found"` date column work correctly.

| Canonical value | Real property | Type |
| --- | --- | --- |
| title | `Job Title` | title |
| company | `Company` | rich_text |
| url | `Apply URL` | url |
| source | `Source` | rich_text |
| posted date | `Data Found` | date |
| job type | `Job Type` | select |
| location | `Location` | select |
| experience | `Experience` | rich_text |
| score | `Match Score` | number |
| summary | `AI Summary` | rich_text |
| matched skills | `Skills Matched` | rich_text |
| missing skills | `Skills Missing` | rich_text |
| status | `Status ` | status |

### SQLite and failed-sync recovery
WAL mode, parameterized queries, unique indexes, and a `runs` audit table.
Each job moves through `new → scored → synced`, with `rejected`, `ai_failed`
and `sync_failed` as terminal/parked states. Failed syncs get an attempt count
and exponential backoff (`next_retry_at`, capped at six hours) for up to
`SYNC_MAX_ATTEMPTS`. Every run first retries due syncs **and re-scores jobs left
`ai_failed`/`new` by an Ollama outage**; `retry` does the same on demand.

### Scheduler
APScheduler with an explicit IANA timezone (`SCHEDULE_TIMEZONE`), a crontab
trigger (`SCHEDULE_CRON`), `max_instances=1` (no overlap), `coalesce=True`
(no thundering herd after downtime) and a one-hour misfire grace window.
`RUN_ON_START=true` adds an immediate startup run.

## Tests

```bash
cd /home/aizard/Documents/JobFinder
./venv/bin/python -m unittest discover -s tests -t . -v
```

**69 unit tests pass.** They cover URL/fingerprint normalization, dedupe,
eligibility edge cases, SQLite lifecycle/backoff/reopen, Notion payload types
(including `"Status "`), Ollama JSON extraction/retries/score normalization,
feed parsing, pipeline orchestration/recovery, config validation and scheduler
timezone math.

### What was verified live (2026-12-06)

- Notion token auth, schema resolution and read access — **PASS**
- Notion page create, read-back of every property, `Apply URL` duplicate lookup,
  and archive cleanup — **PASS**
- Ollama health and real scoring with `qwen2.5:7b` — **PASS**
- Live RSS fetch (Remotive, 15 entries), dry-run scoring, then a second run that
  reported 2 duplicates and 0 re-scores — **PASS**
- Full chain: job → eligibility → real Ollama score (85) → real Notion create →
  read-back → archive — **PASS**
- Scheduler process starts and computes the next fire time in `Asia/Kolkata` —
  **PASS**

### Not verified live

- Waiting for the 09:00 cron fire itself (only startup and next-fire math were
  tested)
- A non-dry-run pipeline across all five feeds (would write many rows)
- Notion rate limiting under high volume
- Windows/macOS

## Security notes

- `.env` is now mode `600` and `.gitignore` excludes it, `venv/`, `*.db` and logs.
- Logs mask the Notion token; SQL uses bound parameters; feed downloads are size
  capped; URLs are scheme-validated before reaching Notion.
- **Action required:** the token was originally world-readable (`644`) and was
  printed into this review session. Rotate it in Notion
  (Settings → Connections → the “AI Job Finder” integration) and update
  `NOTION_TOKEN` before treating the deployment as secure.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| Notion 404 / “Could not find database” | Share the database with the integration (••• → Connections) and verify `NOTION_DATABASE_ID`; run `python -m jobfinder discover` |
| `model ... is not available` | `ollama pull qwen2.5:7b`, or set `OLLAMA_MODEL` to a model from `ollama list` |
| Ollama connection refused | Start the daemon: `ollama serve` |
| Nothing is synced | Check `list`; lower `MIN_MATCH_SCORE`, widen `ALLOWED_LOCATIONS`, or run `retry` |
| Scheduler timezone wrong | Use an IANA name such as `Asia/Kolkata`, not `IST` |
