# OmicsFlow — 小型测序团队的组学分析平台

> FastAPI + Nextflow + Celery 的组学分析平台：从测序仪下机数据到可审计的分析结果。
> 本版本（v0.3.0）重点是**可启动性、可审计性和诚实降级**——所有能力都能在干净主机上实测复现。

![OmicsFlow](OmicsFlow.png)

---

## 这一版修了什么（v0.3.0）

上一版（v0.2.0）在功能清单上很完整，但存在三类会在真实部署时立即暴露的问题。这一版逐一修正，并补上测试来防止回归。

### 1. 后端原先无法导入

| 问题 | 后果 | 现在 |
|---|---|---|
| `services/nextflow.py` 在 import 时 `mkdir("/data/output")` | 任何没有该目录的主机 `import api.main` 直接 `PermissionError`，测试也起不来 | 路径改为**懒解析**（`services/paths.py`），导入零副作用 |
| `services/database.py` 在 import 时创建 engine | 导入即要求可达的 PostgreSQL + driver | engine **首次使用时**才创建 |
| `api/ai.py` 引用不存在的 `services.ai_chat` | `POST /ai/chat` 运行时 500 | 已实现 `ai_chat.py` |
| `services/celery_tasks.py` 引用不存在的 `services.download_service` | 定时清理任务每次失败 | 已实现 `download_service.py` |
| `services/__init__.py` 在包导入期实例化 Nextflow | 连带触发上面的 `mkdir` | 改为 PEP 562 惰性导出 |

已在**无 PostgreSQL、无 `/data/output`** 的干净环境验证：`from api.main import app` 成功，115 个测试通过。

### 2. "6 个 AI 智能体" 其实是关键词查表

原实现扫描一段自由文本里的 "single cell"/"rna" 等词，命中就返回 `confidence: 0.9`，**从不打开任何文件**。对实验室平台这是最危险的失效模式：错误建议和正确建议看起来一模一样。

重写后每个智能体都有**证据契约**：

- **数据管家** 真实读取 FASTQ 首条记录（gzip 解压 + header + 读长 + 质量），据此判断平台、单双端、以及 10x 的 barcode 几何（R1 24–30bp + R2 ≥ 50bp）。**bulk RNA-seq 与 WGS 在该层级无法区分时，明确返回 `unknown` 而不是猜。**
- **方案顾问** 从 `services/pipeline_catalog.py`（唯一真相源）取管线，并**核对 workflow 文件是否真的存在于磁盘**；缺参数时报告缺失项，不用默认值填充。
- **参数优化师** 从实测输入体积与主机 `/proc/meminfo` 推算线程/内存，并把内存上限压到主机 85%；输入未知时标注为占位值。
- **结果解读员** 先清点输出目录的真实产物；目录为空或只有日志时，**拒绝解读**（"任何解读都会是编造的"）。
- **质控哨兵** 缺指标时返回 `unknown` 而非 `pass`；未定义阈值的指标标记 `unscored`，不静默丢弃。
- **文献助手** 走 NCBI E-utilities 实时检索，返回真实 PMID；网络失败时返回空列表并说明原因，**不再返回无法核验的硬编码"关键论文"**。

每个响应都带 `evidence`（技能文档 id / 观测记录）、`warnings`、`degraded`，可直接被评审复核。

### 3. 440 个 bioSkills 之前不可检索

原 `SkillLoader` 只能按**精确文件名**读取，`registry.yaml` 只提供名字列表——知识库对 API 和 AI 助手实际上不可用。

现在 `services/skills_index.py` 提供按需展开的三层接口（与 agent 运行时的 progressive disclosure 一致）：

```
stats()      廉价的元数据统计
search(q)    BM25 排序 + 片段 + 匹配词
read(name)   只有真正需要时才读全文
```

索引按文件 mtime 自动失效，改完技能文档无需重启。实测：440 篇文档、27,870 个词项。

---

## 参考 Sage-Med-Harness 的改造

[Sage-Med-Harness](https://github.com/uni-medical/Sage-Med-Harness)（arXiv:2612.02356）把上万医学组件标准化、**逐个审计**，并用关系图按需组装 agent。

**能否直接缝合？不能。** 实测确认：

- `sagemed-cli` 是 npm 包，`engines` 要求 **Node ≥ 24.9**（本机 18.20.8）；
- 它是 DSH 插件的 CLI 形态，**没有 documented HTTP/REST API，也没有 Python SDK**；
- `search` / `inspect` 没有公开的 JSON 输出契约。

所以本仓库移植的是**机制**，并原生实现（`services/ecosystem.py` + `services/evaluation.py`）：

| Sage 机制 | OmicsFlow 实现 |
|---|---|
| 组件统一 schema | skill / workflow / module / agent 四类，统一 `id/kind/capabilities/provenance/sha256` |
| 审计卡（静态+规则判定） | 扫 8 类风险信号（子进程、`os.system`、外部调用、凭据、写文件、删除、动态求值、反序列化），**由固定规则出结论**，可复现 |
| 风险分级而非删除 | `no_risk_identified` / `needs_confirmation` / `not_recommended`，标注后由调用方排除 |
| 关系图 | `require`（从 `include {...} from "modules/..."` 真实解析）、`compose_with`、`alternative_to`，每条边带适用条件 |
| 冻结评测门 | `EvaluationGate.freeze()` 对规格取 SHA-256 并锁定；**未冻结则拒绝评测**；缺失产物/指标判为失败而非跳过 |

实测审计结果（484 个组件）：

```
skill 440 · workflow 16 · module 22 · agent 6
no_risk_identified 430 · needs_confirmation 48 · not_recommended 6
关系边 46 条（require 38, compose_with 8）
```

审计同时**查出了文档与现实不符的地方**：`atac` / `tcr` / `qc` 三条管线在 `PIPELINE_REGISTRY` 里声明，但 `workflows/` 下没有对应 `.nf` 文件。现在 `/api/v1/agents/catalog` 会明确列出 `missing`，而不是照旧推荐一个跑不起来的管线。

---

## 快速开始

```bash
git clone https://github.com/liaopingfang22/OmicsFlow.git
cd OmicsFlow

# 后端（无需数据库即可启动；路径默认落在 ./runtime/）
cd backend
pip install -e ".[test]"
uvicorn api.main:app --port 8000
# Swagger: http://localhost:8000/docs

# 测试
pytest tests -q        # 115 passed
```

数据库与 Redis 仅在需要持久化/异步队列时配置：

```bash
cp .env.example .env
# DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/omicsflow
# REDIS_URL=redis://localhost:6379/0
uvicorn api.main:app --port 8000
```

LLM 能力（对话、解读）是可选的：

```bash
ANTHROPIC_API_KEY=...   # 或 OPENAI_API_KEY=...
```

**没有配置 key 时**，平台不会假装在推理：`/ai/chat` 返回 `mode: "offline_rules"`，智能体返回 `degraded: true` 并说明原因。

---

## 新增 / 重写的 API

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/agents/intake` | 识别下机数据 → 推荐管线（串起两个智能体） |
| POST | `/api/v1/agents/advise` | 管线建议 + 磁盘可用性 |
| POST | `/api/v1/agents/optimize` | 按实测输入与主机容量分配资源 |
| POST | `/api/v1/agents/interpret` | 清点产物并解读（空目录拒绝解读） |
| POST | `/api/v1/agents/qc` | 指标打分（缺指标 → unknown） |
| POST | `/api/v1/agents/literature` | 真实 PubMed 检索 |
| POST | `/api/v1/agents/plan` | 只出方案，明示"未执行" |
| POST | `/api/v1/agents/grounding-check` | 用冻结门校验回答是否有证据支撑 |
| GET | `/api/v1/ai/skills?q=` | 440 篇技能的 BM25 检索 |
| GET | `/api/v1/ecosystem/stats` | 审计统计与风险占比 |
| GET | `/api/v1/ecosystem/components` | 按 kind / 风险上限筛选组件 |
| GET | `/api/v1/ecosystem/components/{id}/neighbors` | 关系图遍历 |
| GET | `/api/v1/ecosystem/gates` | 冻结评测规格 + hash |

---

## 项目结构（只列实际存在的）

```
OmicsFlow/
├── backend/
│   ├── api/            13 个路由模块（含新增 agents.py, ecosystem.py）
│   ├── services/
│   │   ├── paths.py            懒解析路径（修复 import 期 mkdir）
│   │   ├── llm.py              统一 LLM 客户端，显式降级
│   │   ├── skills_index.py     BM25 技能索引
│   │   ├── pipeline_catalog.py 管线唯一真相源
│   │   ├── ecosystem.py        组件审计 + 关系图
│   │   ├── evaluation.py       冻结评测门
│   │   ├── ai_chat.py          对话（修复缺失模块）
│   │   ├── download_service.py 打包/分享/清理（修复缺失模块）
│   │   └── agents/             7 个模块（6 智能体 + base 契约）
│   └── tests/          10 个测试文件，115 个用例
├── workflows/          16 个 Nextflow 工作流
├── modules/            20 个模块目录 / 22 个 .nf
├── skills/             440 个 bioSkills
├── frontend/           React 10 个页面
└── .github/workflows/ci.yml    含"干净环境可导入"回归守卫
```

---

## 已知限制

这些是**当前的真实状态**，不是待办清单的美化：

- `workflows/` 只有 16 个文件，`atac` / `tcr` / `qc` 未实现；API 会如实报告 `missing`。
- 前端未接入 v0.3.0 的新端点（生态审计、技能检索），仍是 10 个页面的既有功能。
- 文献助手依赖 NCBI 网络；离线环境下会返回空并标注失败原因。
- 组件审计是**静态**扫描，不能证明运行期安全——它标注风险，不消除风险。
- 无 LLM key 时，解读与对话为规则模式；此时结论的证据来自文件观测与技能文档，而非模型推理。
- `bioSkills` 内容来自 [GPTomics/bioSkills](https://github.com/GPTomics/bioSkills)，各自保留原许可。

## 许可

MIT License
