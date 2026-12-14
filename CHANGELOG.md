# Changelog

All notable changes to OmicsFlow are documented here.
This project follows [Semantic Versioning](https://semver.org/).

## [0.3.0] — 2026-12-14

Auditability and startup-correctness release. Every claim below was verified by
running the code on a clean host (no PostgreSQL, no `/data/output`); the test
suite grew from 61 to 115 cases.

### Fixed — the backend could not be imported

- **`services/nextflow.py` created `/data/output` at import time.** Any host
  without that directory failed at `import api.main` with `PermissionError`,
  taking the API, the OpenAPI schema and the whole test suite with it. Paths are
  now resolved lazily through `services/paths.py`; importing is side-effect free.
- **`services/database.py` built the engine at import time**, requiring a live
  driver and URL. The engine is now created on first use, and SQLite gets no
  pool-sizing kwargs (which it rejects).
- **`services/__init__.py` instantiated Nextflow during package import**,
  firing the `mkdir` above. Replaced with PEP 562 lazy exports.
- **`POST /ai/chat` returned 500**: `api/ai.py` imported `services.ai_chat`,
  which did not exist. Implemented.
- **Scheduled download cleanup always failed**: `services/celery_tasks.py`
  imported `services.download_service`, which did not exist. Implemented.

### Changed — agents now carry evidence, and degrade explicitly

- Rewrote all six agents. Each returns `evidence`, `warnings` and a `degraded`
  flag instead of a bare `confidence: 0.9`.
- Data steward reads the first FASTQ record (gzip-aware) to derive platform,
  pair structure and 10x barcode geometry. Bulk assays that are genuinely
  ambiguous at this level return `unknown` rather than a guess.
- Pipeline advisor checks that the recommended `.nf` file **exists on disk** and
  reports missing inputs instead of defaulting them.
- Parameter optimizer sizes from measured input volume and host memory
  (`/proc/meminfo`), capping at 85% of RAM; unknown input is labelled a
  placeholder.
- Results interpreter inventories real artifacts and **refuses to interpret an
  empty directory**.
- QC sentinel returns `unknown` (not `pass`) when metrics are absent, and
  `unscored` for metrics with no defined threshold.
- Literature agent queries NCBI E-utilities live and returns real PMIDs; on
  failure it returns an empty list with the reason instead of hard-coded
  citations that cannot be verified.

### Added — searchable skill corpus

- `services/skills_index.py`: BM25 index over `skills/*.md` with mtime-based
  invalidation, three-tier progressive disclosure (`stats` / `search` / `read`).
  The previous loader could only read by exact filename, so the 440-document
  knowledge base was effectively unreachable from the API.
- Tokenizer splits `single_cell` into `single` + `cell`, which previously made
  whole assay families unsearchable.

### Added — Sage-Med-Harness mechanisms, natively implemented

Direct integration is not possible: `sagemed-cli` requires Node >= 24.9, ships
as a DSH plugin CLI, and documents no HTTP API, Python SDK or JSON contract for
`search`/`inspect`. The *mechanisms* were transplanted instead:

- `services/ecosystem.py` — component registry with audit cards (8 risk
  signal classes, deterministic rule-based verdicts), relation graph
  (`require` parsed from real `include {...} from "modules/..."` statements,
  `compose_with`, `alternative_to`) with applicability conditions.
- `services/evaluation.py` — frozen evaluation gates: `freeze()` hashes the
  spec and locks it; an unfrozen gate refuses to evaluate; missing artifacts or
  metrics count as failures, never skips.

Audit on this repository: 484 components, 46 relations; 430
`no_risk_identified`, 48 `needs_confirmation`, 6 `not_recommended`.

### Added — API

`agents` and `ecosystem` routers: `/agents/{intake,advise,optimize,interpret,qc,literature,plan,grounding-check,catalog}`
and `/ecosystem/{stats,rebuild,components,components/{id}/neighbors,gates}`.
`/ai/skills` is now a BM25 search, with `/ai/skills/stats` and
`/ai/skills/categories`.

### Added — single source of truth for pipelines

`services/pipeline_catalog.py` reconciles the declared pipeline list with the
workflow files actually on disk. This surfaced a documentation error:
`atac`, `tcr` and `qc` were advertised as pipelines but have no `.nf` file.

### Security

- `cancel_workflow` no longer shells out to
  `pkill -f 'nextflow.*-name <run_id>'` with an interpolated run id (command
  injection sink, and could kill unrelated processes). It now signals the PID it
  spawned.
- `run_dir` sanitises the run id to a single path segment, closing `../` traversal.
- Download archives store members by basename only; share paths are re-validated
  against the share root before serving; tokens compare with `hmac.compare_digest`.
- Nextflow's stdout pump previously `break`-ed on the first line containing
  "ERROR", abandoning child output and risking a pipe deadlock. It now logs to a
  file and drains fully with a bounded tail.

### Documentation

- README and this changelog now report verified counts: 16 workflows (not 17),
  440 skills (not 438), 20 module directories / 22 `.nf` files.
- Removed capability claims for modules that do not exist in the tree; they are
  listed under "known limitations" instead.

### Testing

- 61 → 115 tests. New coverage: skill index (9), agents (21), evaluation gates
  (12), path safety + download service (12).
- CI adds an explicit guard that `from api.main import app` succeeds on a bare
  runner, which is the regression test for the reported startup failure.

## [0.2.0]

Initial public feature set: 16 Nextflow workflows, RBAC, Celery, sequencer
integration, GEO/SRA/PubMed search, Plotly visualisation, multi-agent scaffold.

## [0.1.0]

Initial commit.
