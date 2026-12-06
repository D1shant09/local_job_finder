# Graph Report - JobFinder  (2026-12-06)

## Corpus Check
- Corpus is ~14,548 words - fits in a single context window. You may not need a graph.

## Summary
- 406 nodes · 1183 edges · 13 communities (11 shown, 2 thin omitted)
- Extraction: 85% EXTRACTED · 15% INFERRED · 0% AMBIGUOUS · INFERRED: 183 edges (avg confidence: 0.88)
- Token cost: 12,400 input · 3,600 output

## Community Hubs (Navigation)
- SQLite Database & Models
- Ollama Scoring & Profile
- Feed Normalization & Ingestion
- Configuration & Resume Parsing
- Pipeline Orchestration & Recovery
- Notion Sync & Payloads
- Eligibility Filtering Rules
- CLI & Config Validation
- Documentation & Dependencies
- Scheduler & Cron
- Pipeline Test Suite

## God Nodes (most connected - your core abstractions)
1. `Database` - 43 edges
2. `Job` - 41 edges
3. `Pipeline` - 29 edges
4. `AIResult` - 28 edges
5. `Settings` - 27 edges
6. `OllamaClient` - 27 edges
7. `evaluate()` - 23 edges
8. `NotionSync` - 22 edges
9. `PipelineTests` - 20 edges
10. `build_properties()` - 18 edges

## Surprising Connections (you probably didn't know these)
- `PipelineTests` --uses--> `Database`  [INFERRED]
  tests/test_pipeline.py → jobfinder/db.py
- `NotionPayloadTests` --uses--> `Job`  [INFERRED]
  tests/test_notion_payload.py → jobfinder/models.py
- `NotionPayloadTests` --uses--> `AIResult`  [INFERRED]
  tests/test_notion_payload.py → jobfinder/models.py
- `FakeOllama` --uses--> `AIResult`  [INFERRED]
  tests/test_pipeline.py → jobfinder/models.py
- `FakeOllama` --uses--> `OllamaError`  [INFERRED]
  tests/test_pipeline.py → jobfinder/ollama_client.py

## Import Cycles
- None detected.

## Hyperedges (group relationships)
- **End-to-End Job Discovery Pipeline** — readme_rss_ingestion, readme_normalization, readme_sqlite_persistence, readme_eligibility_rules, readme_ollama_scoring, readme_notion_sync [EXTRACTED 1.00]
- **Failure Recovery Flow** — readme_retry_backoff, readme_job_status_lifecycle, readme_notion_sync, readme_ollama_scoring, readme_pipeline_orchestration [EXTRACTED 1.00]
- **Resume Profile Derivation Flow** — readme_resume_profile, readme_profile_mode, readme_ollama_scoring, readme_sqlite_persistence [EXTRACTED 1.00]

## Communities (13 total, 2 thin omitted)

### Community 0 - "SQLite Database & Models"
Cohesion: 0.08
Nodes (9): cmd_init_db(), cmd_list(), cmd_schema(), Database, AIResult, Job, NotionSync, DatabaseTests (+1 more)

### Community 1 - "Ollama Scoring & Profile"
Cohesion: 0.08
Nodes (15): cmd_profile(), cmd_smoke_ollama(), truncate(), _coerce_bool(), _coerce_list(), _coerce_score(), extract_json_object(), normalize_ai_result() (+7 more)

### Community 2 - "Feed Normalization & Ingestion"
Cohesion: 0.09
Nodes (18): collapse_ws(), content_hash(), fingerprint(), normalize_url(), parse_date(), _slug(), strip_html(), _extract_company() (+10 more)

### Community 3 - "Configuration & Resume Parsing"
Cohesion: 0.11
Nodes (12): _get(), _get_bool(), _get_float(), _get_int(), _get_list(), _resolve_path(), discover_resume(), load_resume_text() (+4 more)

### Community 4 - "Pipeline Orchestration & Recovery"
Cohesion: 0.14
Nodes (9): _build(), cmd_retry(), cmd_run(), cmd_schedule(), _iso(), utcnow(), RunStats, Pipeline (+1 more)

### Community 5 - "Notion Sync & Payloads"
Cohesion: 0.13
Nodes (12): build_properties(), _clean_date(), _clean_number(), _clean_url(), _norm(), NotionError, NotionSchemaError, _payload_for() (+4 more)

### Community 6 - "Eligibility Filtering Rules"
Cohesion: 0.17
Nodes (10): evaluate(), _location_matches(), required_years(), _too_old(), _word_pattern(), Decision, is_remote(), EligibilityTests (+2 more)

### Community 7 - "CLI & Config Validation"
Cohesion: 0.15
Nodes (11): build_parser(), cmd_check(), cmd_discover(), cmd_feeds(), cmd_smoke_notion(), main(), _sample_ai(), _sample_job() (+3 more)

### Community 8 - "Documentation & Dependencies"
Cohesion: 0.11
Nodes (24): AI Job Finder, jobfinder CLI, Job Dedupe Fingerprint, Job Status Lifecycle, Job Normalization, Schema-Driven Notion Property Mapping, Notion Sync, Local Ollama JSON Scoring (+16 more)

### Community 9 - "Scheduler & Cron"
Cohesion: 0.15
Nodes (6): build_scheduler(), describe_schedule(), validate_timezone(), FakePipeline, SchedulerTests, settings()

### Community 10 - "Pipeline Test Suite"
Cohesion: 0.26
Nodes (5): FakeNotion, FakeOllama, make_job(), PipelineTests, fetcher()

## Knowledge Gaps
- **11 isolated node(s):** `PROFILE_MODE Configuration`, `Schema-Driven Notion Property Mapping`, `notion-client`, `APScheduler`, `feedparser` (+6 more)
  These have ≤1 connection - possible missing edges or undocumented components. (Counts symbols only; 90 node(s) total have ≤1 connection when file, concept and rationale nodes are included.)
- **2 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `Job` connect `SQLite Database & Models` to `Ollama Scoring & Profile`, `Feed Normalization & Ingestion`, `Pipeline Orchestration & Recovery`, `Notion Sync & Payloads`, `Eligibility Filtering Rules`, `CLI & Config Validation`, `Pipeline Test Suite`?**
  _High betweenness centrality (0.152) - this node is a cross-community bridge._
- **Are the 5 inferred relationships involving `Database` (e.g. with `AIResult` and `Job`) actually correct?**
  _`Database` has 5 INFERRED edges - model-reasoned connections that need verification._
- **What connects `PROFILE_MODE Configuration`, `Schema-Driven Notion Property Mapping`, `notion-client` to the rest of the system?**
  _11 weakly-connected nodes found - possible documentation gaps or missing edges._
- **Should `SQLite Database & Models` be split into smaller, more focused modules?**
  _Cohesion score 0.07885304659498207 - nodes in this community are weakly interconnected._
- **Why does `Database` connect `SQLite Database & Models` to `Pipeline Test Suite`, `Feed Normalization & Ingestion`, `Pipeline Orchestration & Recovery`, `CLI & Config Validation`?**
  _High betweenness centrality (0.098) - this node is a cross-community bridge._
- **Are the 8 inferred relationships involving `Job` (e.g. with `Database` and `evaluate()`) actually correct?**
  _`Job` has 8 INFERRED edges - model-reasoned connections that need verification._
- **Should `Ollama Scoring & Profile` be split into smaller, more focused modules?**
  _Cohesion score 0.08458646616541353 - nodes in this community are weakly interconnected._