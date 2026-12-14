# OmicsFlow

Self-hosted bioinformatics platform for sequencing teams: Nextflow pipelines, an
auditable skill corpus, and agents that cite their evidence.

```bash
pip install omicsflow
omicsflow init      # prepare ~/.omicsflow (SQLite, no PostgreSQL needed)
omicsflow doctor    # check what is and is not usable on this machine
omicsflow serve     # http://localhost:8000
```

No PostgreSQL, Redis or Node required for the default `local` mode.

---

## Install

```bash
pip install omicsflow                # default: SQLite + in-process queue
pip install 'omicsflow[server]'      # + PostgreSQL, Redis, Celery
```

Python ≥ 3.10. Verify with:

```bash
omicsflow doctor
```

`doctor` reports each item as `PASS` / `WARN` / `FAIL` with a fix, rather than a
single unhelpful "ok".

## Modes

| Mode | Database | Queue | Use for |
|---|---|---|---|
| `local` (default) | SQLite | in-process asyncio | a workstation or laptop |
| `server` | PostgreSQL | Redis + Celery | one shared team server |
| `hpc` | PostgreSQL | Redis + Celery | PBS/Slurm clusters |

```bash
omicsflow init --mode server
omicsflow serve --mode server
```

## CLI

```bash
omicsflow init                    # create ~/.omicsflow + config.toml
omicsflow doctor                  # environment check
omicsflow serve --port 8000       # API (+ web UI when bundled)

omicsflow pipeline list           # which assays are actually runnable
omicsflow pipeline show rnaseq

omicsflow skill search "16S dada2 denoise"
omicsflow skill show bio-microbiome-amplicon-processing
omicsflow skill stats

omicsflow assets fetch --url <archive.tar.gz>
omicsflow assets verify
omicsflow assets freeze           # pin a corpus by SHA-256
```

## Pipelines

18 assays are declared; `omicsflow pipeline list` reports which have a workflow
file on disk. Three (`atac`, `tcr`, `qc`) are declared without an implementation
and are shown as `MISS`, not silently offered.

| Assay | Tools |
|---|---|
| `rnaseq` | STAR, Salmon, FastQC, MultiQC |
| `wgs` / `wes` | BWA-MEM2, GATK |
| `de` | edgeR, DESeq2 |
| `cnv` | CNVkit |
| `metagenomics` | Kraken2, Bracken |
| `amplicon` | DADA2, Phyloseq |
| `scrnaseq` | Scanpy, Scrublet, CellTypist |
| `chipseq` | Bowtie2, MACS3, HOMER |
| `smrna` | miRDeep2, miRge3 |
| `somatic` | Mutect2 |
| `methylation` | Bismark, methylKit |
| `longread` | Minimap2, Sniffles, Clair3 |
| `spatial` | Squidpy |
| `proteomics` | MaxQuant, DIA-NN |

## Agents

Seven agents, each of which states what it is *for* and what it must refuse.
Every response carries `evidence`, `warnings`, and `degraded` — an agent that
could not check something says so instead of returning confident-looking text.

| Agent | Scope | Refuses |
|---|---|---|
| Data Steward | detect assay, pairing, read length from FASTQ | distinguishing bulk RNA-seq from WGS without metadata |
| Pipeline Advisor | pick pipeline and tools for a known assay | choosing parameters |
| Param Optimizer | threads / memory / time from real resources | choosing a pipeline |
| Literature Agent | real PubMed E-utilities lookups | inventing citations |
| QC Sentinel | metrics against declared thresholds | reporting `pass` for a metric it could not read |
| Results Interpreter | summarise artefacts on disk | interpreting an empty output directory |
| Orchestrator | route between the above | answering outside all scopes (`unrouted`) |

No LLM key? The platform runs in rule-based mode and labels answers `degraded`.

## Skill corpus

440 markdown documents (BM25-indexed, ~27.9k terms) covering alignment, variant
calling, single-cell, spatial, methylation, metagenomics and more.

The corpus is **not** redistributed in the wheel: its per-document provenance and
redistribution terms have not been verified. It is fetched on first use into
`~/.omicsflow/assets/skills` and verified against a pinned SHA-256 manifest:

```bash
omicsflow assets fetch --url <archive.tar.gz>
omicsflow assets verify
```

Verification happens before installation; a tampered or partial download is
rejected, never promoted. To manage the corpus yourself, place the `.md` files
there and run `omicsflow assets verify`.

## Web UI and API

- API docs: `http://localhost:8000/docs`
- Health: `http://localhost:8000/health`
- The web UI is served by the same process **when bundled**; a source install
  builds it separately (`cd frontend && npm run build`).

## Development

```bash
pip install -e '.[dev,test]'
pytest
python -m build --wheel
```

Layout:

```
src/omicsflow/
├── cli.py            # init / serve / doctor / pipeline / skill / assets
├── config.py         # layered settings, local|server|hpc
├── paths.py          # XDG paths, fetched-corpus precedence
├── assets.py         # SHA-256 verified first-run corpus download
├── api/              # FastAPI routers
├── agents/           # 7 agents + orchestrator
├── services/         # skills index, ecosystem audit, evaluation gates
├── models/           # ORM + schemas
└── assets/           # workflows (16) + modules (22), bundled
```

## Known limitations

- `atac`, `tcr`, `qc` are declared pipelines without workflow files.
- The web UI is not yet bundled into the wheel; the package is API-only.
- Nextflow workflows are statically validated (all 38 `include` targets exist)
  but not executed end-to-end in CI — no Nextflow in the build environment.
- `skills/` corpus licensing must be confirmed before public redistribution.

## License

MIT. Third-party components and the skill corpus retain their own terms.
