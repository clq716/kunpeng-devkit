## 配置规则

- 本文件是配置参考和默认值来源；不要把示例域名当成真实配置。
- 配置值优先级：用户本次明确输入 > 已填写配置 > 本文件默认值。
- `<...>` 表示必须替换的占位符；空列表使用 `[]`，不要保留示例注释作为值。

### 配置摘要

| 配置                              | 类型         | 默认值                                                       | 必填条件              | 说明                                                         |
| --------------------------------- | ------------ | ------------------------------------------------------------ | --------------------- | ------------------------------------------------------------ |
| `WORKER_COUNT`                    | integer      | `3`（未计算/资源计算失败时的默认）                              | 否                    | 并发执行单元数；默认由由统一前置门禁基于实际资源计算，计算失败时回退为 3；         |
| `WORKER_STALL_TIMEOUT_MIN`        | integer      | `20`                                                         | 否                    | 单任务无进展限时（分钟）：stdout/stderr、阶段记录、运行记录、BuildKit 和任务容器状态均无变化才判定停滞；批量控制器复用本参数并在内部换算为秒 |
| `OUTPUT_TAG_PREFIX`               | string       | `arm64`                                                      | 否                    | 生成镜像的 tag 前缀，格式 `<prefix>-<project>:latest`        |
| `OUTPUT_DOCKERFILE_DIR`           | string       | `arm_builds_{date}/dockerfiles/{project}`                    | 否                    | 生成 Dockerfile 的存储目录，`{date}`/`{project}` 自动替换    |
| `REPORT_DIR`                      | string       | `arm_builds_{date}/build_reports`                            | 否                    | 构建报告输出目录，`{date}` 自动替换                          |
| `MAX_RETRY`                       | integer      | `3`                                                          | 否                    | 单次构建最大重试次数，超出标记 `FAILED(EXCEEDED_ATTEMPTS)`   |
| `BUILD_TIMEOUT_MIN`               | integer      | `60`                                                         | 否                    | 单次构建超时时间（分钟），超出标记 `FAILED(TIMEOUT)`         |
| `CGROUP_BASE`                     | string       | cgroup2 挂载点（通常 `/sys/fs/cgroup`）                      | 否                    | 批量控制器创建任务 cgroup 的基础目录；非 root 部署需指向已委派的可写子树，且父组需在 `cgroup.subtree_control` 中下放 `cpu`/`memory`/`pids` |
| `GIT_HOSTS`                       | list[string] | 无                                                           | 是                    | ARM 执行机可直连的内网 Git 域名                              |
| `INTERNAL_REGISTRIES`             | list[string] | 无                                                           | 是                    | ARM 执行机可直连的内网 Docker 镜像仓库域名                   |
| `INTERNAL_PYPI_HOSTS`             | list[string] | `[]`                                                         | `AIRGAP_MODE=true` 时 | ARM 执行机可直连的内网 PyPI 地址；无则设 `[]`                |
| `AIRGAP_MODE`                     | boolean      | `false`                                                      | 否                    | `true` 时所有依赖必须走内网，公网域名标注 `[WARN-PUBLIC-URL]` |
| `PIP_INDEX_URL`                   | string       | 阿里云 PyPI                                                  | 否                    | pip 镜像源 URL，仅 `AIRGAP_MODE=false` 时生效                |
| `PIP_TRUSTED_HOST`                | string       | 与 index 主机一致                                            | 否                    | pip 信任的域名，需与 `PIP_INDEX_URL` 主机名一致              |
| `CUDA_PACKAGES_SKIP`              | list[string] | 见 6                                                         | 否                    | 按前缀匹配删除 CUDA 相关包                                   |
| `TORCH_VERSION_MAP`               | map          | 见 6                                                         | 否                    | CUDA 版 torch → CPU-only 版本映射                            |
| `FORCE_VERSION_OVERRIDES`         | map          | `networkx>=2.6`                                              | 否                    | 在 Dockerfile 末尾追加 `pip install` 覆盖指定包版本          |
| `X86_AI_MIGRATION_DIR`            | string       | 无                                                           | 远程采集时必填        | x86_64 采集机上 ai-migration 工具包目录的绝对路径（优先 `/opt/huawei/devkit` 安装目录，无则工作目录） |
| `X86_HOST`                        | string       | 无                                                           | 远程采集时必填        | x86_64 采集机 SSH 地址，格式 `<user>@<host>`                 |
| `AI_MIGRATION_TOOL_VERSION`       | string       | `26.2.T5`                                                    | 否                    | ai-migration 工具包版本号，用于拼装下载 URL（下载路径与文件名均含此版本号）；定位步骤用 `*` 通配，不受此值约束 |
| `AI_MIGRATION_TOOL_DOWNLOAD_BASE` | string       | `https://kunpeng-repo.obs.cn-north-4.myhuaweicloud.com/Kunpeng%20DevKit` | 否                    | 工具包下载基址（OBS 根目录，不含版本号）。下载 URL = `${AI_MIGRATION_TOOL_DOWNLOAD_BASE}/Kunpeng%20DevKit%20${AI_MIGRATION_TOOL_VERSION}/DevKit-AI-Migration-Tool-${AI_MIGRATION_TOOL_VERSION}-Linux-<arch>.tar.gz`（ARM64 用 `Kunpeng`，x86_64 用 `x86-64`） |
| `agent_preference`                 | string       | 无                                                           | 否                    | 用户指定的 Agent 类型（`agent.adapters` 中的键名，如 `opencode` / `devkitai` / 客户工具名）；未指定时使用 `agent.default_type` |
| `execution_strategy`               | string       | 自动探测                                                     | 否                    | 批量 Worker 执行策略；在调用脚本前完成策略决策：有可用 CLI 时调用脚本控制器（`cli`），无可用 CLI 时走子 Agent 或串行（不调用脚本）；串行时 WORKER_COUNT 强制为 1 |

## 目录

- [1. 执行与并发参数](#1-执行与并发参数)
- [2. 构建输出](#2-构建输出)
- [3. 内网仓库地址（必填）](#3-内网仓库地址必填)
- [4. 内网隔离模式](#4-内网隔离模式)
- [5. pip 镜像源](#5-pip-镜像源)
- [6. CUDA / GPU 包处理](#6-cuda--gpu-包处理)
- [7. 版本强制覆盖](#7-版本强制覆盖)
- [8. x86_64 远程采集配置](#8-x86_64-远程采集配置)
- [9. 工具包版本与下载](#9-工具包版本与下载)
- [10. 默认常量（不可配）](#10-默认常量不可配)
- [11. 批量迁移配置（batch-migration.yaml）](#11-批量迁移配置batch-migrationyaml)

---

## 1. 执行与并发参数

本节仅定义参数取值；调度与恢复遵循主 Skill 的全局约束。参数说明详见上方配置摘要表。

---

## 2. 构建输出

| 配置                    | 默认值                                      |
| ----------------------- | ------------------------------------------- |
| `OUTPUT_TAG_PREFIX`     | `"arm64"`                                   |
| `OUTPUT_DOCKERFILE_DIR` | `"arm_builds_{date}/dockerfiles/{project}"` |
| `REPORT_DIR`            | `"arm_builds_{date}/build_reports"`         |
| `MAX_RETRY`             | `3`                                         |
| `BUILD_TIMEOUT_MIN`     | `60`（分钟）                                |

---

## 3. 内网仓库地址（必填）

> **启动前必须确认**：以下三项中所有 `<...>` 占位符已替换为实际值，否则启动校验不通过。

| 配置                  | 默认值 |
| --------------------- | ------ |
| `GIT_HOSTS`           | 无     |
| `INTERNAL_REGISTRIES` | 无     |
| `INTERNAL_PYPI_HOSTS` | `[]`   |

---

## 4. 内网隔离模式

| 配置          | 默认值  |
| ------------- | ------- |
| `AIRGAP_MODE` | `false` |

---

## 5. pip 镜像源

> 仅当 `AIRGAP_MODE=false` 时生效；`true` 时使用 `INTERNAL_PYPI_HOSTS[0]`。

| 配置               | 默认值                                      |
| ------------------ | ------------------------------------------- |
| `PIP_INDEX_URL`    | `"https://mirrors.aliyun.com/pypi/simple/"` |
| `PIP_TRUSTED_HOST` | `"mirrors.aliyun.com"`                      |

---

## 6. CUDA / GPU 包处理

> 本 Skill 默认面向无 NVIDIA GPU 的鲲鹏 CPU 场景。以下配置控制 CUDA 相关包的删除与 CPU 版本替换；目标 ARM64 环境具备受支持的 GPU/CUDA 栈时，应显式调整这些配置。

| 配置                 | 默认值                                            |
| -------------------- | ------------------------------------------------- |
| `CUDA_PACKAGES_SKIP` | `["nvidia-", "triton", "cuda-", "cudnn", "nccl"]` |
| `TORCH_VERSION_MAP`  | 见下表                                            |

**`TORCH_VERSION_MAP` 默认映射**：

| CUDA 版                                       | CPU-only 替代 |
| --------------------------------------------- | ------------- |
| `2.8.0+cu124` / `2.7.0+cu124` / `2.6.0+cu124` | `2.6.0`       |
| `2.5.0+cu121` / `2.4.0+cu121`                 | `2.4.1`       |
| `2.3.0+cu121`                                 | `2.3.1`       |
| `2.2.0+cu121`                                 | `2.2.2`       |
| `2.1.0+cu118`                                 | `2.1.2`       |
| `2.0.0+cu118`                                 | `2.0.1`       |

> 如需锁定特定版本，可在此补充映射关系。其他 `+cuXXX` 版本先验证 CPU-only 包是否存在，再决定是否去掉后缀。

---

## 7. 版本强制覆盖

| 配置                      | 默认值                  |
| ------------------------- | ----------------------- |
| `FORCE_VERSION_OVERRIDES` | `{"networkx": ">=2.6"}` |

| 包         | 覆盖版本 | 原因                                                         |
| ---------- | -------- | ------------------------------------------------------------ |
| `networkx` | `>=2.6`  | networkx 2.2 在 Python 3.10 不兼容（`collections.Mapping` 已移除） |

---

## 8. x86_64 远程采集配置

> 仅当当前机器为 ARM64 且需要远程 x86_64 采集机时生效。完整环境检查流程见 [x86_remote_setup_reference.md](references/x86_remote_setup_reference.md)。

| 配置                   | 默认值     | 说明                                                         |
| ---------------------- | ---------- | ------------------------------------------------------------ |
| `X86_HOST`             | 无（必填） | x86_64 采集机 SSH 地址，格式 `<user>@<host>`                 |
| `X86_AI_MIGRATION_DIR` | 无（必填） | x86_64 采集机上 ai-migration 工具包目录的绝对路径（优先为 DevKit 安装目录 `/opt/huawei/devkit` 下，如 `/opt/huawei/devkit/DevKit-AI-Migration-Tool-<version>-Linux-x86-64`；无则工作目录下，如 `<工作目录>/DevKit-AI-Migration-Tool-<version>-Linux-x86-64`；工具包获取方式见 [x86_remote_setup_reference.md](references/x86_remote_setup_reference.md) 步骤 2/2.1） |

**使用示例**：

```bash
X86_HOST=user@192.168.1.100
X86_AI_MIGRATION_DIR=/home/user/arm_builds_20260831/DevKit-AI-Migration-Tool-${AI_MIGRATION_TOOL_VERSION}-Linux-x86-64
```

> x86_64 采集机上的所有操作通过 `${X86_AI_MIGRATION_DIR}/ai-migration image-migration <subcommand>` 调用。

---

## 9. 工具包版本与下载

> 工具包版本号与下载基址在此集中维护。**定位步骤一律用 `*` 通配**（`ls /opt/huawei/devkit/DevKit-AI-Migration-Tool-*/ai-migration`、`ls <工作目录>/DevKit-AI-Migration-Tool-*/ai-migration`），匹配任意已安装版本，**不依赖本节版本号**；本节版本号仅用于拼装下载 URL。

### 9.1 ai-migration 工具包

| 配置                              | 默认值                                                       | 说明                                                         |
| --------------------------------- | ------------------------------------------------------------ | ------------------------------------------------------------ |
| `AI_MIGRATION_TOOL_VERSION`       | `26.2.T5`                                                    | ai-migration 工具包版本号，下载路径与文件名均含此版本号，下游下载步骤经 `${AI_MIGRATION_TOOL_VERSION}` 引用 |
| `AI_MIGRATION_TOOL_DOWNLOAD_BASE` | `https://kunpeng-repo.obs.cn-north-4.myhuaweicloud.com/Kunpeng%20DevKit` | 工具包下载基址（OBS 根目录，不含版本号）。下载 URL = `${AI_MIGRATION_TOOL_DOWNLOAD_BASE}/Kunpeng%20DevKit%20${AI_MIGRATION_TOOL_VERSION}/DevKit-AI-Migration-Tool-${AI_MIGRATION_TOOL_VERSION}-Linux-<arch>.tar.gz`（ARM64 用 `Kunpeng`，x86_64 用 `x86-64`） |

**使用示例**：

```bash
# 下载 URL 拼装（ARM64 主控端）
curl -LO ${AI_MIGRATION_TOOL_DOWNLOAD_BASE}/Kunpeng%20DevKit%20${AI_MIGRATION_TOOL_VERSION}/DevKit-AI-Migration-Tool-${AI_MIGRATION_TOOL_VERSION}-Linux-Kunpeng.tar.gz

# 下载 URL 拼装（x86_64 采集机）
curl -LO ${AI_MIGRATION_TOOL_DOWNLOAD_BASE}/Kunpeng%20DevKit%20${AI_MIGRATION_TOOL_VERSION}/DevKit-AI-Migration-Tool-${AI_MIGRATION_TOOL_VERSION}-Linux-x86-64.tar.gz
```

> 定位与获取的完整优先级（`/opt/huawei/devkit` → 工作目录 → 下载 → 跨机传输 → 请求用户）见 SKILL.md「工具定位」与 [x86_remote_setup_reference.md](references/x86_remote_setup_reference.md) 步骤 2/2.1。下载属系统环境变更，执行前须按 SKILL.md「系统环境变更确认」请求用户确认。若上述直链失效（如版本目录调整），可在 DevKit 下载门户 `https://kunpeng-community.rnd.huawei.com/zh/developer/devkit/downloadNew` 手动查找对应架构与版本的工具包。
### 9.2 DevKitAI 工具包

> DevKit AI是鲲鹏DevKit的AI增强解决方案，通过深度融合鲲鹏领域知识库与鲲鹏DevKit原子化工具能力，构建一个智能化、高效化的迁移、开发、诊断调优服务，**仅支持 Linux ARM64（鲲鹏）架构**

| 配置                              | 默认值                                                       | 说明                                                         |
| --------------------------------- | ------------------------------------------------------------ | ------------------------------------------------------------ |
| `DEVKITAI_VERSION`                | `26.2.RC1`                                                   | DevKitAI 版本号，下载路径与文件名均含此版本号 |
| `DEVKITAI_DOWNLOAD_BASE`          | `https://kunpeng-repo.obs.cn-north-4.myhuaweicloud.com/Kunpeng%20DevKit` | DevKitAI 下载基址（OBS 根目录，不含版本号）。下载 URL = `${DEVKITAI_DOWNLOAD_BASE}/Kunpeng%20DevKit%20${DEVKITAI_VERSION}/DevKit-AI-${DEVKITAI_VERSION}-Linux-Kunpeng.tar.gz` |

**下载 URL 示例**：

```bash
# DevKitAI 仅支持 Linux ARM64
curl -LO ${DEVKITAI_DOWNLOAD_BASE}/Kunpeng%20DevKit%20${DEVKITAI_VERSION}/DevKit-AI-${DEVKITAI_VERSION}-Linux-Kunpeng.tar.gz
```

> ⚠️ **DevKitAI 仅支持 Linux ARM64**：不存在 x86_64、macOS 或 Windows 版本。当前运行环境为 x86_64 或非 Linux 时，不得尝试下载或启用 DevKitAI 适配器，或在docker中测试使用。

若上述直链失效（如版本目录调整），可在 DevKit 下载门户 `https://www.hikunpeng.com/zh/developer/devkit/downloadNew` 查找对应架构与版本的工具包。

---

## 10. 默认常量（不可配）

以下常量在流程中硬编码使用，不在配置文件中直接修改，但可在特殊需求时参考。

| 常量                    | 值                                                           | 用途                               | 定义位置                                  |
| ----------------------- | ------------------------------------------------------------ | ---------------------------------- | ----------------------------------------- |
| `MIN_DISK_SPACE_GB`     | `10`                                                         | 每个独立容器任务的最小磁盘可用空间 | 主 Skill 全局约束                         |
| `NPM_REGISTRY`          | `https://registry.npmmirror.com`                             | npm 默认镜像源                     | `references/build_knowledge_reference.md` |
| `APACHE_MIRROR`         | `https://archive.apache.org`                                 | Apache 归档镜像                    | `references/build_knowledge_reference.md` |
| `DOCKERHUB_OFFICIAL`    | `https://registry-1.docker.io/v2/`                           | DockerHub 官方 registry            | 主 Skill 全局约束                         |
| `DOCKERHUB_MIRROR_LIST` | `mirror.ccs.tencentyun.com`, `docker.mirrors.ustc.edu.cn`, `hub-mirror.c.163.com`, `registry.cn-hangzhou.aliyuncs.com`, `mirrors.huaweicloud.com` | DockerHub 国产镜像站探测顺序       | 主 Skill 全局约束                         |

---

## 11. 批量迁移配置（batch-migration.yaml）

- **文件位置**：`<run-dir>/config/batch-migration.yaml`；`--prepare-intake` 时自动生成，已存在则不覆盖。
- **生成方式**：控制器读取 `templates/batch-migration-config.example.yaml`，把 `${WORKER_COUNT}` 等占位符替换为本机资源推荐值后写入，**逐字段注释原样保留**。修改模板即同时修改生成结果与字段说明，不要在控制器里另写一份结构。
- **依赖**：YAML 为唯一格式，需要 PyYAML（`pip install pyyaml`）；缺失时 `--prepare-intake` 和加载配置都会直接报错，不会改写为 JSON。
- **结构约束**：`scheduler` 与 `agent` 两节必填，`preflight` 可省略；`agent.adapters.<名称>` 的键名即 Agent 类型。
- **命令约束**：`command` / `configured_command` / `probe_command` 必须是参数数组，不经 Shell；`command` 必须包含 `{prompt_path}`，可用 `{task_dir}`、`{task_id}`；不可写入明文凭据、`--privileged` 或任意 Shell 片段。
- **逐字段含义、类型与默认值**：见 `templates/batch-migration-config.example.yaml` 的注释；单位与确认方式见 `references/batch_migration.md` 第 3 节。
