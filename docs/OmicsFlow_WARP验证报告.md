# OmicsFlow × WARP/Cromwell 本地可行性验证报告

日期：2026-12-18
验证对象：WARP `RNAWithUMIsPipeline_v1.0.20`（WDL 1.0）+ Cromwell 92 / 91 本机执行

## 1. 环境

| 项 | 实测 |
|---|---|
| CPU / 内存 / 磁盘 | 128 核；251 GB 内存；/storeData 剩余 23 TB |
| Java | /home/master/.jdk17（OpenJDK 17.0.14）；PATH 默认 11.0.33.1 |
| Docker daemon | 可用，但当前用户不在 docker 组，需 `sudo docker` 执行 |
| 网络 | GitHub / storage.googleapis.com 可达；us.gcr.io、gcr.io 等镜像仓库不可达 |

## 2. 已完成的验证

| 步骤 | 命令/操作 | 结果 |
|---|---|---|
| 下载 WARP release 资产 | GitHub release `RNAWithUMIsPipeline_v1.0.20`：.wdl / .zip / .options.json | 成功（9.7 KB / 9.2 KB / 3 B） |
| WDL 校验 | `java -jar womtool-92.jar validate RNAWithUMIsPipeline_v1.0.20.wdl` | **Success!** |
| 输入清单 | `womtool inputs` | 162 条（顶层 22 条：12 个 File 输入 + 10 个 String 等） |
| 最小 WDL 跑通 | Cromwell 91 + `ubuntu:22.04` | Succeeded，`out.txt` = `hello warp-verify`，rc=0 |

## 3. 遇到的阻塞（实测）

### 3.1 镜像拉取不可达（最直接阻塞）
- WARP 任务 runtime 引用 `us.gcr.io/broad-gotc-prod/...`、`us.gcr.io/broad-gatk/gatk:4.6.1.0` 等镜像（已从 `tasks/wdl/RNAWithUMIsTasks.wdl` 确认）。
- `us.gcr.io` TCP 443 连接超时；`gcr.io`、`eu.gcr.io`、`asia.gcr.io`、`us-docker.pkg.dev`、`docker.pkg.dev` 均超时；`registry-1.docker.io` 超时。
- Docker Hub 镜像可走 `docker.m.daocloud.io`（实测 busybox、ubuntu 拉取成功）。
- gcr 代理逐个试过：`gcr.nju.edu.cn` → manifest unknown；`gcr.sreok.cn` → HTTP 500；`m.daocloud.io/gcr.io/...` → denied；`gcr.hub1/hub3.nat.tf` → 502。
- 结论：**目前拿不到 WARP 需要的任何 us.gcr.io 镜像**。

### 3.2 Cromwell 版本对 `docker:` 属性的兼容性
- Cromwell 92 + WDL 1.0 + `runtime { docker: "..." }` → 失败：
  `No coercion defined from '...' of type 'cromwell.backend.validation.Containers' to 'String?'`（上游 issue #7846 的同类错误；本机在 version 1.0 也复现）。
- Cromwell 92 改 `runtime { container: "..." }` → Succeeded。
- Cromwell 91 + `docker:` → 可执行（但要求镜像内有 `/bin/bash`，Cromwell 以 `--entrypoint /bin/bash` 启动；`busybox:1.36` 因无 bash 失败，`ubuntu:22.04` 成功）。
- 结论：本机需要 **Cromwell 91**（保留 WARP 的 `docker:` 写法），或等 Cromwell 93 修复。

### 3.3 gs:// 输入无法直接使用
- 用 WARP 官方测试 JSON（`RNAWithUMIsPipeline` hg38 fastqs，20 个 key）在 Cromwell 91 跑：
  `Could not build the path "gs://..." ... Supported filesystems are: HTTP, LinuxFileSystem` —— 本机未装 gsutil/gcloud，Cromwell 无 GCS 文件系统。
- 用 HTTPS 访问 `storage.googleapis.com` 实测：
  - 参考可下：starIndex 27.0 GB、ref 3.1 GB、gtf 150 MB、refFlat 42 MB、rRNA 等等（HTTP 200）
  - 测试 FASTQ（`pd-test-storage-public` bucket）→ HTTP 403，无公开读权限。
- 结论：需要把参考下载到本地并改写 JSON 路径；测试 FASTQ 需另找公开数据或提供自有输入。

## 4. 结论

- WARP 的 WDL 语法、输入清单、Cromwell 本地引擎本身都没有问题（womtool validate 通过；Cromwell 91 跑通了本地 docker 任务）。
- **完整 WARP 管线本机尚不能跑通**，卡在两处：① us.gcr.io 镜像不可达；② 输入是 gs:// 且测试 FASTQ 不可公开访问、本机无 gsutil。
- 下一步取舍：
  1. 在内网 registry 中导入 WARP 镜像（需能访问 gcr 的机器/代理），或配置能代理 us.gcr.io 的网络出口；
  2. 下载参考到 NFS 并做路径改写（gs:// → 本地），或提供自有 FASTQ；
  3. 固定 Cromwell 91（WARP WDL 用 `docker:`），并配置 `docker.hash-lookup.enabled=false` 避免访问 auth.docker.io 超时。
