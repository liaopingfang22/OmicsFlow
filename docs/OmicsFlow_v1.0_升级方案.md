# OmicsFlow v1.0 升级方案：从"仓库"到"安装包"

> 参照对象：OmicOS（本地优先、技能按需展开、专科智能体分工、固定可复现流程）
> 基线：v0.3.0（commit `0cc430a`）
> 撰写日期：2026-12-14

---

## 一、先说结论

**能做成安装包，但不是加个 `pyproject.toml` 就行。**

我实际 build 了 wheel 并装进干净环境验证，拿到三条硬证据：

**证据 1：现在的 wheel 是"空壳"。** `python -m build --wheel` 能成功，产物 96 KB、56 个文件、纯 Python 代码。里面**没有 440 篇技能、没有 16 个 workflow、没有 22 个模块**——这些都在 `backend/` 之外，打包工具根本看不见。

**证据 2：装进干净环境直接崩。** 把 build 出的 wheel 装进全新 venv 后：

```
import services  → OK
import config    → ModuleNotFoundError: No module named 'config'
import api.main  → ModuleNotFoundError: No module named 'config'
import omicsflow → ModuleNotFoundError
```

`config.py` 是 `backend/` 下的单文件模块，不在 `packages.find` 的 `include = ["api*", "models*", "services*"]` 里，所以没有被打包。结果是**装上了却跑不起来**。

**证据 3：114 处顶层导入挡住了命名空间迁移。** `backend/` 下直接写 `from config` / `from services.database` / `from models.database` 共 114 处。这些只有把 `backend/` 当工作目录才成立；一旦发布到 PyPI，`config`、`api`、`models`、`services` 全是无命名空间的通用名，会与用户环境里任何同名包冲突。`services` 这种名字尤其危险——它现在能 import 成功，很可能是撞上了别的包。

所以 v1.0 的第一件事是**包命名空间迁移**（`backend/services/database.py` → `src/omicsflow/services/database.py`），这是机械但绕不过去的地基。

除此之外还缺三样当前完全没有的东西：

| 缺失 | 现状实测 | v1.0 需要 |
|---|---|---|
| CLI 入口 | `pyproject.toml` 无 `[project.scripts]` | `omicsflow` 命令 |
| 前端托管 | `main.py` 无 `StaticFiles`，前端必须另起 vite/nginx | 后端直接服务编译后的 `dist/` |
| 零依赖启动 | 默认要 PostgreSQL + Redis | SQLite + 进程内队列，开箱可用 |

好消息是**依赖其实不必那么重**，这两条也是实测的：

- `task_queue.py` 本来就是 `_tasks: dict` 进程内实现，Redis 只在 `services/celery_app.py` 里用到 → Celery 可以降级为可选 extra
- ORM 用通用 `JSON` + `String(36)`，实测在 **SQLite 上 `create_all` 成功建成全部 10 张表**。只有 `database/schema.sql` 这个手写 DDL 脚本里有 6 处 `JSONB`，不影响 ORM 路径

---

## 二、目标形态

### 2.1 安装与启动

```bash
pip install omicsflow
omicsflow init                 # 建 ~/.omicsflow，SQLite，写默认配置
omicsflow doctor               # 环境自检：nextflow/java/singularity/磁盘/参考基因组
omicsflow serve                # 起 API + 托管前端 → http://localhost:8000
```

`pip install` 之后应当**立刻可用**，不需要 PostgreSQL、Redis、Node，也不需要改一行配置才能跑起来。

### 2.2 三档运行模式

对应 OmicOS 的"本地 / 服务器"分层，用一个 `--mode` 切换，而不是三套代码：

| 模式 | 数据库 | 队列 | 认证 | 适用 |
|---|---|---|---|---|
| `local`（默认） | SQLite | 进程内 asyncio | 关闭（单用户） | 个人工作站、笔记本 |
| `server` | PostgreSQL | Redis + Celery | RBAC 四角色 | 团队共用一台服务器 |
| `hpc` | PostgreSQL | Redis + Celery | RBAC | 接 PBS/Slurm 集群 |

`local` 是默认值。这点很重要：现在的默认配置指向 `postgresql+asyncpg://...` 和 `/data/output`，在没有这些的主机上连 import 都过不去。

---

## 三、包结构

```
omicsflow/                         # PyPI 包名
├── pyproject.toml                 # [project.scripts] omicsflow = omicsflow.cli:main
├── src/omicsflow/
│   ├── cli.py                     # init/serve/doctor/skill/agent/run/status/audit/gate
│   ├── config.py                  # 分层：默认 → ~/.omicsflow/config.toml → 环境变量 → CLI 参数
│   ├── paths.py                   # XDG 标准：~/.omicsflow/{data,db,logs,refs}
│   ├── api/                       # 现有 routers，仅改导入前缀
│   ├── agents/                    # base + 7 个专科 + 路由表
│   ├── skills/                    # loader + BM25 index（已在 v0.3.0 建好）
│   ├── pipelines/                 # catalog + runner + manifest
│   ├── ecosystem/                 # 审计卡 + 关系图（已在 v0.3.0 建好）
│   ├── evaluation/                # 冻结评测门（已在 v0.3.0 建好）
│   ├── db/                        # 模型 + 迁移
│   └── web/                       # 编译后的前端静态文件
├── assets/
│   ├── skills/                    # 440 篇 markdown（4.7 MB）
│   ├── workflows/                 # 16 个 .nf（68 KB）
│   └── modules/                   # 22 个模块（192 KB）
└── tests/
```

**体积核算**：`skills` 4.7 MB + workflows/modules 0.26 MB + 代码约 1 MB + 前端 dist 约 0.4 MB ≈ **6–7 MB wheel**。可以直接上 PyPI，不需要 Git LFS，不需要首次运行下载。

**关键：资产必须显式声明为 package data**，否则就是实测中那个 96 KB 的空壳。`pyproject.toml` 要这样写：

```toml
[tool.setuptools.packages.find]
where = ["src"]

[tool.setuptools.package-data]
omicsflow = [
  "assets/skills/*.md",
  "assets/workflows/*.nf",
  "assets/modules/**/*.nf",
  "assets/pipelines/*.yaml",
  "assets/deliverables/*.yaml",
  "web/**/*",
]
```

或者把它们放进 `src/omicsflow/assets/`，让 `MANIFEST.in` 配合 `include-package-data = true` 一并收进去。**迁移后必须用实测验证**：build 出 wheel、`unzip -l` 数一遍文件数（应当 ≥ 500 而非 56）、装进干净 venv 后 `omicsflow skill stats` 报出 440 篇。这三步是 P1 的完成判据。

**`v0.3.0` 已建好的三个模块可直接复用**，只改 `from services.x` → `from omicsflow.x`：

- `skills_index.py`（BM25，实测 440 篇 / 27,870 词项）
- `ecosystem.py`（组件审计卡 + 关系图，实测 46 条 `require` 边）
- `evaluation.py`（冻结评测门）

---

## 四、五个改造域

### A. 技能层：从"文档集合"到"按需展开的知识层"

OmicOS 的做法是三级展开——先给一行摘要，命中后再给全文，最后才取资源文件。当前 OmicsFlow 只有"列出全部"和"按精确文件名取"两种操作。

**改造**（`skills_index.py` 已完成 70%，补 API 与 CLI）：

```bash
omicsflow skill search "16S dada2 denoise"       # BM25 → 前 N 条摘要 + 分数
omicsflow skill show bio-microbiome-amplicon-processing   # 全文
omicsflow skill list --category microbiome       # 按类目
omicsflow skill stats                            # 索引规模、词项数
```

HTTP 侧对齐：`GET /api/v1/skills/search?q=` / `GET /api/v1/skills/{name}` / `GET /api/v1/skills/_stats`

**验收**：`skill search "CNV kit copy number"` 的首条必须是 `bio-workflows-cnv-pipeline` 或 `bio-copy-number-gatk-cnv`（v0.3.0 已实测达成）。

---

### B. 智能体层：从"关键词查表"到"分工 + 路由 + 证据契约"

v0.3.0 已把 7 个 agent 改造成证据契约（`evidence` / `warnings` / `degraded`）。还差 OmicOS 最关键的一层：**显式的"何时该用"边界，以及越界时的拒绝**。

**改造 1：路由表**（`agents/routing.py`）

每个 agent 声明触发条件与**不适用范围**，编排器按此分派而非全部串一遍：

```python
ROUTES = {
  "data_steward":     {"when": "新数据到达，需判定 assay / 单双端 / 读长 / 规模",
                       "not_for": "已有矩阵的表达分析"},
  "pipeline_advisor": {"when": "已确定 assay，需选管线与工具",
                       "not_for": "参数调优（→ param_optimizer）"},
  "param_optimizer":  {"when": "管线已定，需线程/内存/时限",
                       "not_for": "选管线"},
  "literature_agent": {"when": "需要方法学参考文献",
                       "not_for": "替代真实数据分析"},
  "qc_sentinel":      {"when": "运行中或运行后核查指标是否越界",
                       "not_for": "结果生物学解读"},
  "results_interpreter": {"when": "产物已落盘，需摘要与关键发现",
                       "not_for": "空目录 / 缺产物时（必须拒绝）"},
}
```

**改造 2：越界拒绝**

编排器收到不在任何 agent 范围内的请求时，返回 `{"status": "unrouted", "reason": ...}`，而不是挑一个最像的硬答。这是 v0.3.0 已经建立的纪律，v1.0 把它变成显式机制。

**验收**：问"帮我判断这个突变致不致病"→ 必须返回 `unrouted`（这属于变异解读，超出 7 个 agent 范围），而不是套用 `results_interpreter`。

---

### C. 流程层：从"脚本集合"到"固定可复现路线 + manifest"

这是对测序团队价值最高的一块，也是当前最大的缺口。

现状问题：`pipeline_catalog.py` 只有"有没有这个 `.nf` 文件"，没有声明输入槽位、参数范围、预期产物。审计已查出 **`atac` / `tcr` / `qc` 三条管线在注册表里但磁盘上没有 `.nf`**——这类漂移正是"没有契约"的后果。

**改造：每个 assay 一份 `pipeline.yaml`**

```yaml
# assets/pipelines/rnaseq.yaml
assay: rnaseq
version: 1.2.0
label: RNA-seq quantification
workflow: rnaseq_workflow.nf

inputs:                       # 槽位声明，未填则拒绝启动
  fastq_dir:    {accept: "*/", required: true}
  sample_sheet: {accept: "*.csv,*.tsv", required: true}
  reference:    {accept: "*.fa,*.fasta", required: true}
  gtf:          {accept: "*.gtf", required: true}

params:                       # 默认 + 合法区间
  threads:      {default: 8,   min: 1,   max: 128}
  method:       {default: star_salmon, enum: [star_salmon, star_only, salmon_only]}

outputs:                      # 声明式产物，评测门据此判 pass/fail
  - "multiqc/multiqc_report.html"
  - "star/*ReadsPerGene.out.tab"
  - "salmon/*/quant.sf"

acceptance:                   # 冻结门（复用 v0.3.0 的 evaluation.py）
  - id: has_multiqc
    kind: artifact_glob
    params: {pattern: multiqc/multiqc_report.html}
  - id: alignment_rate
    kind: numeric_threshold
    params: {file: star/*Log.final.out, field: Uniquely mapped reads %, min: 0.60}
```

**运行时写 `manifest.json`**（这是"可复现"的载体）：

```json
{
  "run_id": "...",
  "assay": "rnaseq", "pipeline_version": "1.2.0",
  "started_at": "...", "finished_at": "...",
  "inputs": [{"slot": "fastq_dir", "path": "...", "sha256": "...", "file_count": 24}],
  "params": {"threads": 16, "method": "star_salmon"},
  "tool_versions": {"nextflow": "24.04.2", "singularity": "3.11.4", "STAR": "2.7.11b"},
  "command": "nextflow run ...",
  "gate": {"name": "run_acceptance:rnaseq", "spec_hash": "...", "status": "pass"}
}
```

**验收**：同一份输入 + 同一份 manifest 重跑，`tool_versions` 与 `params` 逐项一致；改动任一参数会产生新 run_id 且 manifest 记录差异。缺任一必填槽位时**拒绝启动并列出缺哪个**，而不是跑一半失败。

---

### D. 交付层：产物契约自检

OmicOS 有一条纪律很值得抄：**交付前把要求逐字抄进一个 spec 文件，再用脚本核对，最后一行必须打印 ok**。

对测序团队意味着：报告交付前自动核对"客户要的列、要的格式、要的图"是否真的存在。

**改造**（`pipelines/deliverable.py`）：

```yaml
# assets/deliverables/rnaseq_report.yaml
deliverables:
  - path: "report/analysis_report.md"
    required: true
  - path: "report/figures/*.png"
    min_count: 3
  - path: "report/counts/expression_matrix.csv"
    columns: [gene_id, gene_name, sample1, sample2]   # 顺序与拼写逐字核对
```

`omicsflow run` 结束前自动执行；不通过则 run 状态为 `delivered_with_gaps` 并列出缺项，**绝不静默通过**。

**验收**：删掉一张要求的图 → 校验必须失败并指名缺哪张。

---

### E. 环境自检：`omicsflow doctor`

当前没有这个能力，而它是"装了能不能用"的唯一答案。检查项：

| 检查 | 缺失时行为 |
|---|---|
| Python ≥ 3.10 | 报错并给版本 |
| Nextflow ≥ 23.04 | 警告，`run` 不可用 |
| Java（Nextflow 需要） | 报错 |
| Singularity / Docker | 警告，提示用 `-profile docker` |
| 磁盘剩余 ≥ 输入体积 × 3 | 警告 |
| 参考基因组 / 索引是否预建 | 提示需先建索引的管线 |
| 端口 8000 是否被占 | 启动前报错 |

输出不是一句 "OK"，而是逐项 `PASS / WARN / FAIL` 加修复建议，与 `evaluation.py` 的判定口径一致。

---

## 五、前端托管（当前完全缺失）

实测 `main.py` 里没有任何静态文件服务，前端只能 `npm run dev`。安装包必须自包含。

**改造**：

1. 发布时 `npm run build` 产出 `frontend/dist/`
2. 拷入 `src/omicsflow/web/` 作为 package data
3. `main.py` 挂载：

```python
if (web_dir := paths.web_dist()).exists():
    app.mount("/assets", StaticFiles(directory=web_dir / "assets"), name="assets")
    @app.get("/{full_path:path}")
    async def spa(full_path: str):
        # 优先返回真实文件，否则回落 index.html 交给前端路由
        ...
```

关键点：`/api/v1/*` 必须在 SPA 兜底路由**之前**注册，否则所有 API 都会被 `index.html` 吃掉。这个顺序在现有 `api/__init__.py` 已注意过（`/skills/stats` 放在 `/skills/{name}` 前面），沿用同一纪律。

---

## 六、里程碑

| 阶段 | 内容 | 验收 | 估工 |
|---|---|---|---|
| **P1 地基** | 命名空间迁移（114 处导入）、资产声明为 package data、`[project.scripts]`、`init`、`doctor`、SQLite 默认 | 见下方 P1 三条硬判据 | 2 天 |
| **P2 三档模式** | `local/server/hpc` 切换、Celery 降级为 extra、`paths.py` XDG 化 | `local` 模式全流程跑通；`server` 模式测试仍用 PG | 1.5 天 |
| **P3 技能 + 智能体** | 技能 CLI、路由表、越界拒绝 | 越界请求返回 `unrouted`；技能检索 Top1 命中率抽查 | 1.5 天 |
| **P4 流程 + manifest** | `pipeline.yaml` 契约、`manifest.json`、产物自检、评测门接入 | 缺槽位拒绝启动；删一张图校验失败；重跑 manifest 一致 | 2.5 天 |
| **P5 前端 + 文档** | `dist` 托管、README 重写为安装向导、`CHANGELOG` | 浏览器打开 `localhost:8000` 全功能可用 | 1.5 天 |

合计约 **9 个工作日**。P1 是硬前置，P3/P4 可并行。

### P1 的三条硬判据（必须实测，不接受"应该可以"）

```bash
# 判据 1：资产真的进包了（当前实测 56 个文件 → 目标 ≥ 500）
python -m build --wheel
unzip -l dist/omicsflow-1.0.0-py3-none-any.whl | tail -1

# 判据 2：干净环境能装能导（当前实测 import api.main 失败）
python -m venv /tmp/v1 && /tmp/v1/bin/pip install dist/*.whl
/tmp/v1/bin/python -c "import omicsflow.api.main; print('ok')"

# 判据 3：无 PG/Redis/Node 也能起（当前必然失败）
/tmp/v1/bin/omicsflow doctor && /tmp/v1/bin/omicsflow serve --port 8123 &
sleep 5 && curl -sf localhost:8123/api/v1/skills/_stats | head -c 200
```

三条全过才算 P1 完成。当前基线在判据 2 和 3 上都失败，这是已知起点。

---

## 七、明确不做

避免方案膨胀，这些**不纳入 v1.0**：

- **不打包容器镜像**。Singularity `.sif` 动辄数 GB，只声明依赖，由 `doctor` 检查缓存并给拉取命令。
- **不做云端执行**。团队用本地工作站或自有 HPC，不需要调度到云。
- **不搬 IPython 内核**。OmicOS 的内核是为交互式探索服务的；Nextflow 是批处理，硬塞内核只增复杂度。保留"分析会话"概念（`ai_chat.py` 已有内存会话），但不引入代码执行内核。
- **不搬全套记忆分层**。只留团队级偏好（常用物种/参考基因组/默认参数），不做会话记忆树。
- **不引入 LLM 硬依赖**。无 key 时走规则 + 语料检索，`degraded` 如实标注——v0.3.0 已建立这个模式。

---

## 八、与 Sage-Med-Harness 的关系（增量说明）

上一轮已核实：`sagemed-cli` 是 npm 包、硬要求 Node ≥ 24.9、无 HTTP API 与 Python SDK、`search`/`inspect` 无公开 JSON 契约。**无法作为依赖缝合**。

v1.0 继续沿用已落地的做法——移植机制而非代码：组件审计卡、关系图、冻结评测门。本方案新增的 `pipeline.yaml` 契约与 `manifest.json`，方向与 Sage 的"组件可检查、配置可冻结"一致，但用的是本仓库自己的数据格式。

可选增强（不在 P1–P5 内）：在 `omicsflow export --format sagemed` 里把 440 篇技能 + 16 条管线导出为 Sage 兼容的组件清单，**单向导出**，不引入运行时依赖。这样既对齐生态，又不给安装包加 Node 要求。

---

## 九、风险

| 风险 | 影响 | 应对 |
|---|---|---|
| 114 处导入迁移遗漏 | 运行时 `ModuleNotFoundError` | 迁移后用 AST 扫描全量校验（v0.3.0 已写过该扫描脚本），并在干净 venv 里 `import omicsflow.api.main` |
| `atac`/`tcr`/`qc` 无 `.nf` | 目录里声明了却跑不了 | 从 `DECLARED` 移除或补实现；`pipeline list` 明确标 `missing` |
| SQLite 并发写 | `server` 模式多 worker 冲突 | `local` 模式单 worker；`server` 强制 PG，启动时校验 |
| 前端 `dist` 与后端版本漂移 | 页面调不存在的接口 | CI 里 build 后跑一次 smoke test（登录 + 列管线） |
| 技能语料许可 | 440 篇来源与再分发许可未逐条核实 | 发布前核对来源与 LICENSE，必要时改为首次运行下载 |

最后一条需要你在发布前确认：`skills/` 里 440 篇 markdown 的来源与再分发许可，我没有逐条核实过。若来源不明，随包分发有合规风险。
