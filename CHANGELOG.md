# OmicsFlow v1.0 — installable package

> v0.3.0 → v1.0 的改造记录。只写实测确认的事实。

## 一、从"仓库"变成"安装包"

### 命名空间迁移（地基）

`backend/` 下 164 处顶层导入直接写 `from config` / `from services.database` / `from models.database`，只有把 `backend/` 当工作目录才成立。发布到 PyPI 后 `config`/`api`/`models`/`services` 都是无命名空间的通用名，会与用户环境冲突。

已全部迁移为 `from omicsflow.*`，布局改为 `src/omicsflow/`。

**实测证据**（改造前 vs 改造后，同样在干净 venv、`cwd=/`）：

| | v0.3.0 | v1.0 |
|---|---|---|
| `python -m build --wheel` | 成功，**96 KB / 56 文件** | 成功，**159 KB / 100 文件** |
| wheel 内 workflows | **0** | 16 |
| wheel 内 modules | **0** | 22 |
| wheel 内 `config` | **缺失** | 在 |
| 装入干净环境后 `import api.main` | **失败**（`No module named 'config'`） | **成功** |
| `import omicsflow` | 不存在 | 成功 |

### 模块级单例惰性化（真正让 import 成功的原因）

20 个模块在 import 时实例化服务并建目录 / 读配置。这不止是启动问题——它让包**装上了也跑不起来**：

- `storage.py`：`__init__` 里 `Path(settings.storage_path).mkdir()`
- `nextflow.py`、`task_queue.py`、`hpc_scheduler.py`、`celery_tasks.py`、`public_data.py`、`skills_loader.py`：都在 import 期解析目录

已把 10 个服务单例改为 PEP 562 惰性 `__getattr__`，路径解析推迟到首次使用。

### 路径策略

`src/omicsflow/paths.py` 统一所有路径，遵循 XDG：

```
~/.omicsflow/
├── omicsflow.db          # SQLite（local 模式默认）
├── config.toml
├── data/{runs,downloads,shares}
├── logs/
├── cache/
└── assets/skills/        # 首次运行下载
```

`OMICSFLOW_HOME` 可整体重定位。**解析路径不创建目录**——`ensure_runtime_dirs()` 是显式 opt-in。

### 三档模式

| 模式 | 数据库 | 队列 | 需要什么 |
|---|---|---|---|
| `local`（默认） | SQLite | 进程内 asyncio | 只要 Python |
| `server` | PostgreSQL | Redis + Celery | `pip install 'omicsflow[server]'` |
| `hpc` | PostgreSQL | Redis + Celery | 同上 + PBS/Slurm |

实测：`local` 模式下 `import`、`doctor`、`serve` 全部无需 PostgreSQL/Redis/Node。

### CLI

```bash
omicsflow init [--mode local|server|hpc]   # 建 home + config.toml
omicsflow doctor                          # 逐项 PASS/WARN/FAIL + 修复建议
omicsflow serve [--port 8000]             # API +（若打包了）前端
omicsflow pipeline list|show              # 管线可用性
omicsflow skill search|show|list|stats    # 技能检索
omicsflow assets verify|freeze|fetch      # 语料校验/冻结/下载
```

### 前端托管

`main.py` 之前没有任何静态文件服务，前端只能另起 vite/nginx。现在若 `web/` 存在则挂载，SPA 兜底路由**在 API 路由之后**注册，不会吞掉 `/api/*`。

## 二、技能语料：改为首次运行下载

按用户决定，440 篇 markdown **不再随包分发**（其上游来源与再分发许可未逐条核实）。

`src/omicsflow/assets.py` 实现：

- **先验证后安装**：每个文件比对 SHA-256，不匹配即拒绝
- **原子落地**：解压到临时目录，整批校验通过才 promote，中断不会留下"看起来完整"的半成品
- **离线可诊断**：无网络时报错给出可执行的替代路径（手工放置 + `assets verify`），不静默返回空语料

工作流（16）与模块（22）是仓库自有 MIT 资产、共 260 KB，仍随包分发。

## 三、审计发现并修复的真实缺陷

### 3.1 16 个 workflow 的 include 路径错位（此前无人发现）

```
include { FASTQC } from "${projectDir}/modules/quality_control/qc.nf"
```

`projectDir` = `.nf` 主脚本所在目录（`workflows/`），但 `modules/` 在仓库根。**这 16 条管线按原布局一条都跑不起来。**

已改为 `${projectDir}/../modules/...`，38 处 include 全部校验指向真实存在的文件（0 缺失）。

### 3.2 测试限流污染（真 bug，非测试问题）

`conftest.py` 设的是裸 `RATE_LIMIT_RPM`，而限流器读取的是带前缀的设置。改名后原变量失效 → 限流器按 IP 累积 → 长测试跑到底部时无关测试被 429。已改为 `OMICSFLOW_RATE_LIMIT_RPM`。

### 3.3 测试库跨用例共享

`file::memory:?cache=shared` 是全进程共享一个库，一个测试注册的用户会漏到下一个，导致**单独跑通过、全量跑失败**。已改为每个测试独立临时 SQLite 文件。

### 3.4 版本号硬编码

`main.py` 有 3 处硬编码版本（`0.2.0` / `0.3.0`），`/health` 报的版本与实际不符。已统一读 `settings.version`。

## 四、测试

| | v0.3.0 | v1.0 |
|---|---|---|
| 测试数 | 115 | **137** |
| 状态 | 全过 | 全过 |

新增 `tests/test_packaging.py`（22 个）覆盖：路径不建目录、local 默认 SQLite、语料冻结/篡改检测/缺失检测、下载成功与拒绝未验证内容、CLI 各子命令、`doctor` 在空机上不崩。

## 五、已知限制

- **`atac` / `tcr` / `qc` 三条管线在注册表声明但无 `.nf` 文件**，`pipeline list` 会标 `MISS`
- **前端未随 wheel 打包**（`frontend/dist` 未在构建流程内），当前为 API-only；`doctor` 会 WARN
- **Nextflow 未端到端实跑**：本机无 nextflow，include 路径修复靠静态校验（38/38 存在），未做真实执行验证
- **会话级技能语料来源许可**仍需人工确认后方可公开分发
