# assets/wdl — WDL/Cromwell 接入资产（流程侧）

本目录承载 OmicsFlow 双引擎路线中 **WDL（Cromwell）引擎的资产侧**：适配工具、
镜像来源映射、Cromwell 91 配置模板与本地冒烟最小用例。

对应 `docs/OmicsFlow_半月优化计划.md` §2.3 的六项：

| §2.3 项 | 归属 | 本目录状态 |
|---|---|---|
| 1. CromwellService（womtool validate → inputs JSON → cromwell run → metadata/abort） | services/（后端，非本目录） | 未实施 |
| 2. pipeline_catalog 增加 engine 字段 + WARP release tag 固定 | services/（catalog 定义） | 未实施 |
| 3. Cromwell outputs JSON → 产物指纹登记 | services/ | 未实施 |
| 4. gs:// 输入本地化 | **本目录**（改写工具 + 前缀映射约定） | 工具已就位；映射表暂无已验证条目 |
| 5. 镜像来源（内网导入 / 离线 tar） | **本目录**（镜像清单来源与映射表） | 清单与候选已记录；无 enabled 映射（见下） |
| 6. 验收门（一条 WARP 管线本地跑通才可宣称接入） | 全局 | **未达成，禁止宣称 WARP 已接入** |

## 文件

| 文件 | 用途 |
|---|---|
| `tools/wdl_adapt.py` | 自包含离线适配工具（stdlib only）：`inventory` / `map-images` / `runtime-attr` / `localize-inputs` |
| `image_registry_map.json` | 镜像来源映射与网络实测状态。当前 `prefix_rules` 与 `image_overrides` 均为空——**没有任何一条映射有 pull 实证**，工具因此不会改写任何镜像引用 |
| `cromwell_local91.conf` | Cromwell 91 覆盖配置模板（docker.hash-lookup 关闭、call-caching 开启）。自定义 backend 段未经实跑校验，不写入 |
| `smoke/smoke_local.wdl` + `smoke_inputs.json` + `run_smoke.sh` | 最小可复现用例（对应验证报告 §2.2 已跑通的 hello 模式） |

## 为什么固定 Cromwell 91

Cromwell 92 对 WDL 1.0 `runtime { docker: "..." }` 报
`No coercion defined from ... Containers ... to String?`（上游 issue #7846 同类，
本机 2026-12-18 复现）。两条路：

1. 固定 Cromwell 91，保留 WARP 的 `docker:` 写法（当前拍定路线）；
2. 若被迫用 92，用 `python3 tools/wdl_adapt.py runtime-attr <wf.wdl> --to container -o <out>` 做属性改写。

注意 Cromwell 91 以 `--entrypoint /bin/bash` 启动容器，镜像内必须有 bash
（busybox:1.36 失败，ubuntu:22.04 成功——均为 2026-12-18 实测）。

## 工具用法

```bash
# 1) 从（下载到本地的）WARP WDL 提取镜像清单——逐个落实镜像来源的第一步
python3 tools/wdl_adapt.py inventory RNAWithUMIsPipeline_v1.0.20.wdl

# 2) 按映射表改写镜像（未映射条目保留原文并列入报告，绝不静默改写）
python3 tools/wdl_adapt.py map-images <in.wdl> -m ../image_registry_map.json -o <out.wdl> --report report.json

# 3) gs:// 输入本地化（未映射的 gs:// 值原样保留并报告 unresolved）
python3 tools/wdl_adapt.py localize-inputs <inputs.json> -m <gs_map.json> -o <out.json>
```

## 诚实性边界

* 本工具只做文本/JSON 层的确定性改写，不联网、不校验镜像是否存在、不代表改写后可跑。
* `image_registry_map.json` 目前没有任何 `enabled=true` 规则：2026-12-18 的实测
  只证明了 `docker.1ms.run` 能拉 gatk/picard/horsefish/python（未记录完整路径/tag），
  因此候选映射放在 `candidates_pending_pull_verification`，逐条 `docker pull`
  实证后才能提升为正式规则。
* `fgbio`、`samtools-star`、`umi_tools`、`rnaseqc`、`tag-tools` 五个镜像公共源
  无现成版本，需内网 registry 导入或离线 `docker save` 传输（§2.3 第 5 项）。
* 本目录冒烟用例的最小 hello 在 2026-12-18 已于 Cromwell 91 验证过等价形态；
  `run_smoke.sh` 本身（2026-12-19 固化）**尚未在本机回放**——当前环境无 jar、
  docker 需 sudo。在具备 artifacts 的机器回放成功之前，它是配方而非已通过的测试。

## 打包状态（2026-12-19 已入 wheel）

`pyproject.toml` 的 `[tool.setuptools.package-data]` 已加入本目录的显式打包
规则（`*.json/*.conf/*.md`、`tools/*.py`、`smoke/*`；宙斯 2026-12-19 裁决归
流程侧本轮修改）。用显式模式而非 `assets/wdl/**/*` 是刻意的：测试运行会在
`tools/` 旁生成 `__pycache__/*.pyc`，递归通配会把字节码扫进 wheel。本目录随
wheel 分发由 `tests/test_wdl_adapt.py::test_wdl_assets_are_bundled` 与 wheel
构建内容抽查双重确认。红线不变：**第三方 WARP WDL 本体不进本目录、不打进
wheel**——按 `omicsflow/assets.py` 的约定走首次获取 + SHA-256 固定。
