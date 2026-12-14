# OmicsFlow 可参考的 GitHub 高质量项目调研

> 调研日期：2026-12-14  
> 数据核实方式：Star / Fork / 语言 / 最后推送 / 许可证均通过 GitHub REST API 实时拉取（`api.github.com/repos/{owner}/{repo}`），非第三方快照。论文类项目（CellCraft / BILBO）为文献报道，仓库小、未逐一核实，已单独标注。

---

## 一、结论先行

不存在一个能整体照搬的"完美模板"。严格同时满足 **Python 后端 + React 前端 + 工作流引擎 + 可复现 + 可视化** 的开源项目极少，高 Star 项目往往只覆盖其中两三项。

因此最优策略是 **分层借鉴，各取所长**：

| 层级     | 借鉴方式            | 首选项目                                                |
| ------ | --------------- | --------------------------------------------------- |
| 工作流执行层 | **直接借用为底座，勿自研** | Nextflow + nf-core / Snakemake                      |
| 平台架构层  | **读架构、自己实现**    | Galaxy / Cellenium                                  |
| 前端可视化层 | **抄组件级实现**      | CELLxGENE / Kedro-Viz / Vitessce                    |
| 分析内核层  | **pip 引入，勿重写**  | Scanpy / OmicVerse / clusterProfiler / immunedeconv |
| 数据血缘层  | **pip 引入，勿重写**  | LaminDB / AnnData                                   |

对 OmicsFlow（Python + React，已覆盖 Salmon / DESeq2 / clusterProfiler / MCP-counter / WGCNA / GSVA）而言，**最该补的不是"再写一套工具"，而是工作流引擎、任务调度、数据血缘和前端可视化性能**这四块。

---

## 二、工作流执行层（直接借用，勿自研）

这一层 Star 最高、生态最成熟，是全行业实际在用的基座。合理战略是嵌进平台，而不是自己造轮子。

| 项目                                                                                      |  Star | 语言       | 最后推送       | 许可证        | 借鉴点                                                                    |
| --------------------------------------------------------------------------------------- | ----: | -------- | ---------- | ---------- | ---------------------------------------------------------------------- |
| [nextflow-io/nextflow](https://github.com/nextflow-io/nextflow)                         | 3,553 | Groovy   | 2026-12-13 | Apache-2.0 | 数据流（channel/process）模型；容器版本+参数写入报告；`-resume` 断点续跑；SLURM/LSF/K8s/云执行器抽象 |
| [snakemake/snakemake](https://github.com/snakemake/snakemake)                           | 2,916 | Python   | 2026-12-09 | MIT        | **Python 语法、与 FastAPI 同语言集成成本最低**；文件即依赖；`module/use` 支持子流程组合           |
| [nf-core/rnaseq](https://github.com/nf-core/rnaseq)                                     | 1,418 | Nextflow | 2026-12-11 | MIT        | RNA-seq 标准流水线，直接作为 OmicsFlow 的 RNA-seq 实现；报告规范（MultiQC）与参数契约照抄         |
| [nf-core/modules](https://github.com/nf-core/modules)                                   |   444 | Nextflow | 2026-12-12 | MIT        | 1,400+ 可复用模块、约 80 个子工作流；严格 CI checklist 的工程规范                          |
| [broadinstitute/cromwell](https://github.com/broadinstitute/cromwell)                   | 1,085 | Scala    | 2026-11-24 | —          | WDL 声明式"输入输出契约"最干净，适合参考工作流参数 schema 设计                                 |
| [common-workflow-language/cwltool](https://github.com/common-workflow-language/cwltool) |   376 | Python   | 2026-12-11 | —          | CWL 参考实现，跨平台流程可移植性                                                     |

**选型建议**：OmicsFlow 是 Python 技术栈，若强调与后端同语言、快速集成，选 **Snakemake**；若强调跨机构社区维护、HPC/云规模化与工程规范，选 **Nextflow + nf-core**。二者不要同时自研。

**进阶**：若做"用户拖拽画流程 → 后端生成工作流定义"，参考 **CellCraft**（论文项目，Bioinformatics 2025）的"画布 → 编译成 Snakefile → 容器化执行"链路：前端 Vue.js + Drawflow，后端 FastAPI，PostgreSQL 存元数据，Snakemake 作引擎，Celery + RabbitMQ 调度，Docker 容器化。

---

## 三、平台架构层（读架构、自己实现）

| 项目                                                              |  Star | 技术栈                                                                            | 借鉴点                                                                                                                                                                                     |
| --------------------------------------------------------------- | ----: | ------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| [galaxyproject/galaxy](https://github.com/galaxyproject/galaxy) | 1,919 | Python（FastAPI）+ Vue/TS 前端                                                     | **唯一真正的"平台级"参照**：工具包装（Tool Shed）、工具版本、内容寻址数据版本与完整 lineage、工作流注释、可视化插件体系、Pulsar 分布式执行。架构文档（galaxy-brain / training-material Architecture 系列）值得通读。注意前端是 Vue 不是 React。                     |
| Cellenium（Bayer-Group，Bioinformatics 2023）                      |  未核实到 | Python+GraphQL(Graphene) / PostgreSQL / React+TS+Mantine                       | **最标准的"Python + React 全栈单细胞平台"参照物**：多模态（RNA/ATAC/CITE）语义整合、跨研究查询、交互式细胞注释；用 GraphQL 聚合前端多维查询，比 REST 省很多往返。⚠️ `Bayer-Group/cellenium` 当前 GitHub API 返回 404，疑似迁移或下线，读论文（PMC10257576）与文档即可。 |
| CellCraft（Bioinformatics 2025）                                  |  论文项目 | Vue+Drawflow / FastAPI / PostgreSQL / Snakemake / Celery+RabbitMQ              | 可视化编程到可复现工作流的完整链路模板                                                                                                                                                                     |
| BILBO（Functional & Integrative Genomics 2026）                   |  论文项目 | FastAPI(async) / SQLAlchemy+PostgreSQL / Flet 前端 / Docker Compose / OAuth2+JWT | 自托管、全容器化、端到端 RNA-seq 架构范本；异步任务与鉴权模型可复用；内置 RAG 自动解读层                                                                                                                                     |

> **给 OmicsFlow 的直接启发**：后端 FastAPI + PostgreSQL + Celery/RabbitMQ 这套组合被多个新平台采用，与您的技术栈一致，可作为后端骨架参考；前端 GraphQL 聚合适合"图表密集的多维查询"场景。

---

## 四、前端可视化层（抄组件级实现）

| 项目                                                                      |   Star | 语言         | 许可证         | 借鉴点                                                                                      |
| ----------------------------------------------------------------------- | -----: | ---------- | ----------- | ---------------------------------------------------------------------------------------- |
| [chanzuckerberg/cellxgene](https://github.com/chanzuckerberg/cellxgene) |    792 | JavaScript | MIT         | 单细胞可视化事实标准：WebGL(regl) 点云渲染、客户端分段加载/视锥剔除、R*Tree 空间索引。**抄它的 UMAP 缩放/按需加载/着色策略**，是做好前端最快路径 |
| [kedro-org/kedro-viz](https://github.com/kedro-org/kedro-viz)           |    763 | JavaScript | Apache-2.0  | React + D3 的管线 DAG 可视化，展示血缘、耗时、节点状态、数据统计——现成的"工作流图"前端实现                                  |
| [vitessce/vitessce](https://github.com/vitessce/vitessce)               |    277 | JavaScript | MIT         | 单细胞/空间多模态可视化框架，空间转录组交互视图可直接参考                                                            |
| [GMOD/jbrowse-components](https://github.com/GMOD/jbrowse-components)   |    301 | TypeScript | Apache-2.0  | 基因组浏览器组件化，若 OmicsFlow 需要基因组坐标/覆盖度轨道视图可借用                                                 |
| [kedro-org/kedro](https://github.com/kedro-org/kedro)                   | 11,086 | Python     | NOASSERTION | Data Catalog（数据访问/版本统一抽象）概念值得借，配合 Kedro-Viz 使用                                           |

---

## 五、分析内核层（pip 引入，勿重写）

这一层决定平台"能用"，直接依赖，不要封装自研。

| 项目                                                                        |  Star | 语言     | 许可证          | 定位                                                           |
| ------------------------------------------------------------------------- | ----: | ------ | ------------ | ------------------------------------------------------------ |
| [scverse/scanpy](https://github.com/scverse/scanpy)                       | 2,641 | Python | BSD-3-Clause | 单细胞分析事实标准，可扩到 >1 亿细胞                                         |
| [omicverse/omicverse](https://github.com/omicverse/omicverse)             | 1,400 | Python | GPL-3.0      | 多组学统一框架，把 bulk/scRNA/spatial 收在一个包，增长最快；⚠️ 与您已用的 omicos 生态同源 |
| [scverse/scvi-tools](https://github.com/scverse/scvi-tools)               | 1,743 | Python | BSD-3-Clause | PyTorch 概率模型：整合、自动注释、双细胞、空间解卷积                               |
| [YuLab-SMU/clusterProfiler](https://github.com/YuLab-SMU/clusterProfiler) | 1,252 | R      | NONE(自定义)    | 富集分析，您工具链已在用                                                 |
| [COMBINE-lab/salmon](https://github.com/COMBINE-lab/salmon)               |   949 | Rust   | BSD-3-Clause | 定量，您工具链已在用                                                   |
| [scverse/anndata](https://github.com/scverse/anndata)                     |   794 | Python | BSD-3-Clause | AnnData 数据对象，h5ad 上传/校验/切片的通用契约                              |
| [scverse/squidpy](https://github.com/scverse/squidpy)                     |   622 | Python | BSD-3-Clause | 空间转录组邻域/共定位分析                                                |
| [omnideconv/immunedeconv](https://github.com/omnideconv/immunedeconv)     |   562 | R      | NOASSERTION  | **免疫浸润反卷积统一接口，含 MCP-counter**，与您工具链直接相关                      |
| [laminlabs/lamindb](https://github.com/laminlabs/lamindb)                 |   406 | Python | Apache-2.0   | 数据血缘层：lineage-native 数据湖仓，追踪 notebook/workflow 数据血缘、数据集版本与分支 |

---

## 六、落地组合建议（按优先级）

### P0 — 立即补的工作流与调度层

1. 选定 **Snakemake**（同语言）或 **Nextflow+nf-core**（生态强）作为引擎，把现有 Salmon/DESeq2/clusterProfiler/WGCNA/GSVA 工具链封装成模块。
2. 后端引入 **FastAPI + Celery/RabbitMQ + PostgreSQL** 做任务提交、状态轮询、元数据管理（多平台验证过的组合）。
3. 数据对象统一用 **AnnData/h5ad** 作为上传与中间结果契约。

### P1 — 前端可视化提升

1. UMAP/点云：参照 **CELLxGENE** 的 WebGL + 按需加载思路；数据量大时这是性能分水岭。
2. 管线 DAG/执行状态：参照 **Kedro-Viz**。
3. 图表密集的多维查询：考虑 **GraphQL** 聚合（Cellenium 做法），减少 REST 往返。

### P2 — 可复现与血缘（差异化竞争力）

1. 用 **LaminDB** 或自研 catalog 做数据集版本与数据血缘——"可复现=数据血缘"是平台最难被复制的护城河。
2. 若做空间转录组展示，参考 **Vitessce**。

### P3 — 交互分析体验

1. 参考 **CellCraft** 的"拖拽画流程→编译工作流"，让非编程用户也能编排分析。
2. 参考 **BILBO** 的 RAG 自动解读层，把富集结果转成自然语言生物学解读（契合您的免疫学方向）。

---

## 七、许可证风险提示

| 类别               | 项目                                                                                                                                                                                 | 说明                                                                  |
| ---------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------- |
| 宽松（可商用/改造）       | Nextflow(Apache-2.0)、Snakemake/nf-core/cellxgene/vitessce(MIT)、scanpy/anndata/scvi-tools/squidpy/salmon(BSD-3-Clause)、Kedro-Viz/jbrowse-components(Apache-2.0)、LaminDB(Apache-2.0) | 引用代码/改造基本无忧，保留声明即可                                                  |
| **需谨慎（GPL/强传染）** | **OmicVerse(GPL-3.0)、SCP(GPL-3.0)**                                                                                                                                                | 若 OmicsFlow 计划闭源或商业分发，直接*复制其代码有风险；作为独立进程调用命令行可规*避。Omicos 生态同源，请特别注意 |
| 自定义/未识别          | clusterProfiler(NONE)、Galaxy/Kedro/immunedeconv(NOASSERTION)                                                                                                                       | 以仓库 LICENSE 文件为准，商用前人工确认                                            |



---

## 八、数据溯源说明

- Star / Fork / 语言 / 最后推送 / 许可证：2026-12-14 通过 GitHub REST API 逐一核实（`api.github.com/repos/{owner}/{repo}`）。Star 数为该时刻快照，会随时间变化。
- 论文类项目（CellCraft / BILBO / Cellenium）：信息来自文献与二手报道，其中 Cellenium 原仓库当前返回 404，已明确标注。
- nf-core 生态规模（1,400+ 模块、80+ 子工作流、124+ 流水线、2,600 贡献者）：来自 nf-core 2025 年 Genome Biology 社区论文及其官网。
- 本项目调研未覆盖付费/闭源商业平台。
