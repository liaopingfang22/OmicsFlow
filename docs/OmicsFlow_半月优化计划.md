# OmicsFlow 小型测序团队工作台：半月优化计划（v4）

更新：2026-12-19。目标：单用户工作站内完成建项目、登记样本与数据、提交分析、定位失败、续跑、交付可追溯结果。保留 Nextflow、SQLite 和现有 Web；**2026-12-18 新增决策：分析流程直接借用 WARP 的 WDL 管线库（Cromwell 执行），与 Nextflow 双引擎并存**。不引入分布式队列。

## 0. 起点与证据边界

- 仓库 HEAD 为 `7d5a1d2`（2026-12-19 已推送 GitHub），上一基线 `643fa28`。
- 已运行：`pytest` 全量 **411 项通过**（含 19 项 Nextflow 编译检查）。这是 2026-12-19 的自动化证据，**不是**真实 RNA-seq、浏览器操作或科学产物验收。
- 原 v2 将 `-name` 和 `-resume` 说成互斥是错误的：唯一尝试名称可以配合同一历史 session。恢复还要求启动目录中的 `.nextflow` 缓存与固定的 `work` 目录均可用。无法核实缓存命中时不宣称恢复成功。
- 更多静态检查提示：RNA-seq 工作流与输入 schema 存在不一致；项目、数据集、任务之间尚缺完整归属（Task/Dataset 无 `project_id`）。文件存在、`nextflow inspect`、HTTP 200、零退出码均不代表科学结果已验收。
- 输入并非都属本任务：PBMC 需先明确来源、格式、用途，且新平台数据须获得分析计划批准；大型 mNGS 数据库不是首版依赖。

## 1. 开源借鉴：只引入适用的设计

| 项目 | 借鉴的真实机制 | 本项目落点及边界 |
|---|---|---|
| Nextflow | 会话历史、缓存与 work 配合的恢复，以及 trace/report | 固定运行目录、显式 session、隔离尝试；不自造执行引擎 |
| **broadinstitute/warp** | WDL 版本化管线库；release 提供 WDL / JSON / ZIP；Cromwell、miniWDL、dxWDL 可执行；管线为 Terra 调优 | 新增 **WDL 执行后端（Cromwell 91）**，`pipeline_catalog` 增加 `engine` 字段；WARP 无 mNGS/16S，仍由 Nextflow 承担；云端默认 `gs://` 与 `us.gcr.io` 镜像需本地化 |
| nf-core/rnaseq | 版本化流程、样本表和参数契约 | 上游采用 CSV 的 `sample,fastq_1,fastq_2,strandedness`；当前自有 RNA-seq 是 TSV 的 `sample_id,read1,read2`，需分别核实，不能直接声称兼容 |
| Galaxy | 数据集、历史与工作流的可检查/可复用关系 | 利用现有项目与结果模型建立可回溯关联；不宣称完整 Galaxy 血缘 |
| MultiQC | 汇总工具生成的 QC 报告与数据 | 展示实际生成的 HTML 和可溯源指标；不存在的指标标缺失，不填零 |

参考原文：
- https://www.nextflow.io/docs/latest/cache-and-resume.html
- https://github.com/nf-core/rnaseq/blob/master/docs/usage.md
- https://training.galaxyproject.org/training-material/topics/galaxy-interface/tutorials/history/tutorial.html
- https://github.com/MultiQC/MultiQC
- https://broadinstitute.github.io/warp/docs/get-started
- https://github.com/broadinstitute/warp/releases/tag/RNAWithUMIsPipeline_v1.0.20

## 2. WARP / WDL 管线接入（2026-12-18 决策，进行中）

### 2.1 决策

- 用户拍定：**分析流程直接借用 WARP 的 WDL 管线库**（引入 WDL + Cromwell）。
- WARP 已核实：`pipelines/wdl/` 下有 `rna_seq`、`dna_seq`、`optimus`、`atac`、`multiome`、`peak_calling`、`smartseq2_single_nucleus_multisample`、`scanvi`、`slideseq` 等；`pipelines/nextflow/` 只有一个 README 占位，**没有 Nextflow 管线**。
- 双引擎分工：WARP 有的 assay 走 WDL（Cromwell）；mNGS、16S 等 WARP 没有的继续走 Nextflow。

### 2.2 已做的验证（2026-12-18，实测）

- `womtool 92 validate RNAWithUMIsPipeline_v1.0.20.wdl` → **Success**；`womtool inputs` → 162 条定义，顶层 22 条（含 12 个 File 输入）。
- Cromwell 91 用本地 docker 运行最小 WDL（ubuntu:22.04）→ Succeeded，`out.txt` 内容正确。
- Cromwell 92 在 WDL 1.0 + `runtime { docker: ... }` 报 `No coercion defined from ... Containers ... to String?`（上游 issue #7846 同类）；改 `container:` 可用；Cromwell 91 用 `docker:` 可执行，但要求镜像内有 `/bin/bash`（busybox 失败，ubuntu 成功）。
- 网络实测：`us.gcr.io` / `gcr.io` / `eu.gcr.io` / `asia.gcr.io` / `us-docker.pkg.dev` / `mirror.gcr.io` / `registry-1.docker.io` 全部超时；仅 Docker Hub 代理 `docker.1ms.run` 可用（可拉 gatk、picard、horsefish、python 等）。
- WARP `RNAWithUMIsPipeline` 全流程 23 个 task 共用 10 个镜像；**缺** `fgbio`、`samtools-star`、`umi_tools`、`rnaseqc`、`tag-tools`（均在 `us.gcr.io/*`，Docker Hub 无现成）。
- WARP 官方测试 FASTQ 桶 `pd-test-storage-public` 返回 403；本机无 `gsutil`；参考文件（starIndex 27 GB、ref 3.1 GB、gtf 150 MB 等）可通过 `storage.googleapis.com` 下载。

详见 `docs/OmicsFlow_WARP验证报告.md`。

### 2.3 待实施的 WDL 接入项

1. **CromwellService**：`womtool validate` → 生成 inputs JSON → `cromwell run` → 读 metadata / outputs → abort；call cache 作为续跑语义（与 Nextflow 的 `-resume` 不同）。
2. `pipeline_catalog` 增加 `engine`（`nextflow` | `wdl`）与 WARP release tag 固定（防漂移）；契约由 WDL input 声明生成。
3. 产物登记：Cromwell outputs JSON → 登记指纹，并拷贝回任务目录。
4. 输入本地化：`gs://` 路径改成 NFS 本地路径；参考与参数模板按流程固定（规范 c19）。
5. 镜像来源：内网 registry 导入或离线 `docker save` tar；按 10 个镜像清单逐一落实。
6. **验收门**：一条 WARP 管线在本地 Cromwell 91 跑通、产出预期文件；metadata 能解析出入参与退出码；产物指纹可查。此前不得宣称「WARP 已接入」。

## 3. 自动化接入要求（2026-12-18 用户确认，未实施）

- 下机数据经 **NFS** 到达 OmicsFlow 机器；实验室 **MySQL** 的样本表由建库人员维护，项目号匹配。
- 运营负责人邮箱从 MySQL 邮箱列读取；**数据下机时给送样人发邮件**；**报告人工审核签发后再发给送样人**。
- 参考基因组与参数模板按流程固定，特殊需要才改。
- **验收门**：一个项目从 MySQL 行 + NFS 数据 → 自动校验 → 自动提交 → 报告草稿 → 人工签审 → 邮件发出，且发送记录可查。

详见 `docs/OmicsFlow_自动化接入约定.md`。

## 4. 排期及逐项验收门

### 第 1–3 天：P0 可靠运行与恢复　（部分完成）

1. 区分逻辑运行与每次执行，持久化运行状态、尝试编号、日志、trace、实际启动命令；续跑显式指向原 session，work 和缓存不变，尝试文件互不覆盖。（已做：CLI 续跑）
2. 单执行者持有贯穿生命周期的锁后才能启动与协调；遗留 `queued/running` 标为 `interrupted` 或 `unknown`，终态不动，不据 PID 猜测外部进程状态，不自动重跑。（已做：本地 SQLite + 输出目录双锁、`interrupted` 恢复）
3. Web 明确区分重跑和续跑。生命周期退出时保守处理持有的执行，持久化状态并避免旧执行覆盖新执行。非本进程任务的取消不能冒称成功。（**未做：Web 续跑**）
4. **验收**：隔离 SQLite 和测试流程中断服务后重启；活动状态不永久停留、不动终态、不自动重复启动；连续续跑两次核对 session、trace 的 `CACHED`、预期文件和历史日志。区分直接子进程、进程树和远端作业的证明。

### 第 4–5 天：P0 统一真实输入校验与安全边界　（部分完成）

1. CLI/Web 共享 catalog 和校验函数，对**实际传入**的样本表及参数校验，解决多来源冲突、路径解析和 CSV/TSV 解析；对自有 RNA-seq 核对脚本真正消费的字段、配对关系、文件存在及引用。（已做：共享 `validate_effective_inputs`，接入 CLI 与 Web）
2. 核查样本表 schema、工作流模块连接、参考输入、双端裁剪和转录本/基因输出语义；（已做：`--paired` 与 R1/R2 绑定、publishDir、Salmon 接线；**转录本 vs 基因语义仍未改**）
3. 用证据区分已知工具缺失和未知失败；防止日志、状态、事件跨所有者泄漏，工作流 shell 参数需另行安全处理。（**部分：状态/日志按 owner 过滤；WebSocket 鉴权未做**）
4. **验收**：未知或缺失管线、错列、重复标识、缺文件、参数冲突时不启动子进程；两身份不能越权查看；有证据的失败分类与 unknown 区分。判重规则须与所选流程的技术重复语义一致。

### 第 6–9 天：P1 项目工作台与产物溯源　（未开始）

1. 复用 Project、Sample、Dataset、Task、TaskResult；实现项目详情、样本/数据/运行关联和产物清单。对现有 SQLite 采用可重复迁移，不依赖 `create_all` 升级旧表。
2. 每个产物只登记实际明确发布的文件，关联对应尝试、输入指纹、管线与容器版本、参数、日志和 QC。记录缺失要明确显示，不从目录名推断科学血缘。
3. **验收**：旧库备份后迁移两次不丢数据；浏览器从项目找到各项及产物；变更产物后指纹不匹配，不返回伪造血缘。

### 第 10–12 天：P1 真实 RNA-seq 浏览器闭环　（未开始）

1. 固定流程版本、镜像/工具、公开小数据、参考、样本 ID 和预期关键输出；确认数据来源及许可。遵守新平台数据分析先批准的要求；必要时先给出可确认的分析方案。
2. 实际提交、查看失败或日志、检查 QC 和产物来源；实测数据与模型解释分别标注。仅当工具、镜像、参考与输入具备且获所需批准时执行。
3. **验收**：核对样本 ID、关键表达输出语义、QC 报告与产物指纹；缺 trace 或指标显示缺失。实际报告与文件检查不可用模拟测试替代。

### 第 13–14 天：发布验收　（未开始）

从干净检出构建 wheel、安装后验证前端深链接、数据库升级、备份恢复和单工作站负载；分别记录自动测试、真实 Nextflow、浏览器操作和组学产物证据。未通过或不可验证项不得标可用。

### 新增：WDL / WARP 交接（待排期）

按第 2 节 2.3 的 6 项实施；前置条件是镜像与测试输入问题解决。

## 5. 旧条目处置

| 原条目 | 新处置 |
|---|---|
| 重启恢复、失败分类 | P0，保守 unknown；不凭 PID 推断已停止 |
| 文件证据与模型解读 | P1，与真实结果页同时实施，来源需可回查 |
| 产物血缘、trace | P1，关联真实运行与文件；缺失明确表示 |
| 前端运行与结果闭环 | P1，先做项目与运行详情，不以 HTTP 响应替代浏览器 |
| 中文技能检索 | 后移，不阻塞首版闭环 |
| 全量 h5ad 统一 | 后移，按实际单细胞输入设计 |
| 复杂 DAG | 后移，避免把 include 关系当真实依赖 |
| 跨管线统一报告模板 | 后移，先保证实际报告可回查 |
| 并发压测 | 缩为单工作站负载；历史单次性能数字不当作并发结论 |

## 6. 约束、许可和风险

- 不迁移 Snakemake、不全面引入 GraphQL/LaminDB、不自研调度器；不以单用户为理由忽略实际身份与访问边界。
- `skills/` 不打入 wheel，首次下载也不能自动解决许可问题；分发前核实来源与再分发许可。
- Web 进程内队列不支持多 worker 和分布式保证；孤儿进程仍可能写目录，恢复前必须核查。
- 当前自有 RNA-seq 静态检查部分已修复，但未经真实数据验证；不能称为生产可用。
- WARP/Cromwell 路线：`us.gcr.io` 不可达是硬阻塞；Cromwell 用 91（WARP WDL 用 `docker:` 属性）；不要把它与 Nextflow 的 resume 语义混淆。
- 每个验收项记录实际命令、版本、输入、观察、未测部分与失败；错误或阻塞不转写为成功。

## 7. 执行记录（滚动）

| 日期 | 提交 | 内容 |
|---|---|---|
| 2026-12-14 | `643fa28` | 修 CLI `run` 的 argv/`--resume` 接线，默认 `-w` |
| 2026-12-19 | `7d5a1d2` | 任务生命周期锁与 `interrupted` 恢复；CLI 续跑绑定原 session；Web 任务 owner 检查 / 关停保留 / 终态提交后通知 / outcome_unconfirmed；共享输入校验；RNA-seq 双端裁剪与 publishDir、Salmon 合并接线；report_generator 支持 edgeR 与 NA |
| 2026-12-19 | — | pytest 411 项通过（含 19 项 Nextflow 编译检查） |
| 2026-12-18 | — | WARP `RNAWithUMIsPipeline_v1.0.20` womtool validate 通过；Cromwell 91 hello 跑通；WDL 全流程被镜像与测试数据阻塞（见 `docs/OmicsFlow_WARP验证报告.md`） |

未批准的新平台生物数据分析不启动。**2026-12-19 更新**：本计划已写入仓库 `docs/OmicsFlow_半月优化计划.md`。
