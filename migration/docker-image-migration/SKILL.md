---
name: docker-image-migration
description: >-
  docker-image-migration Skill 主调度文件。用于将 x86_64 Docker 镜像迁移到 linux/arm64（鲲鹏）环境，覆盖有 Dockerfile 的直接迁移与无 Dockerfile 的镜像逆向重构两类场景。负责场景选择、启动门禁、受控并发、构建与运行验证、知识沉淀及中断恢复。不适用范围：Windows 容器迁移、非 Docker 场景（裸机或 VM）、仅需人工替换单行 `FROM` 的极简任务、history 完全不可读且镜像不可运行的场景。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit


---

# Docker 镜像 X86 到 Kunpeng 迁移主控 Skill

## Skill 说明

本 Skill 用于将 x86_64 Docker 镜像迁移到 linux/arm64（鲲鹏）平台，支持两种迁移路径：

- **有 Dockerfile 场景**：基于源码和 Dockerfile 重新构建 ARM64 镜像，适用于可访问源码和构建上下文的项目
- **无 Dockerfile 场景**：基于镜像逆向分析（manifest / history / layer）重构 ARM64 Dockerfile，适用于仅能访问镜像本身的场景

核心能力包括：启动门禁（环境 / 网络 / 配置校验）、受控并发执行、构建与运行验证、失败自动修复（知识库驱动）、知识沉淀及中断恢复。

## 核心原则

- **单一事实来源**：全局调度、告警和失败规则以 `SKILL.md` 为准；场景文件只定义该场景特有的阶段和动作

- **非侵入式探测**：不在 x86_64 机器上执行系统级变更（安装系统软件、修改系统配置、改写软件源等）；需要运行 x86_64 容器的采集/扫描操作统一通过场景包仓（或全局 TOOLS 来源）解压目录中的 `ai-migration` 预编译二进制经 SSH 远程调用（`${AI_MIGRATION_DIR}/ai-migration image-migration <subcommand>`），**不用 `python3` 直接运行脚本**；需要系统级变更时必须先获得用户明确确认

- **系统环境变更确认**：任何对宿主机（ARM64 主控端或 x86_64 远程采集机）系统环境的变更操作，**执行前必须交互式请求用户确认，未确认前不得执行**。包括但不限于：

    - 安装或升级系统软件包（`apt-get install` / `yum install` / `dnf install` / `apk add` 等）
    - 安装或升级 Python / Java / Node.js 等语言运行时
    - 修改系统配置文件（如 `/etc/apt/sources.list`、Docker daemon 配置、环境变量等）
    - 添加或修改系统用户/用户组（如 `usermod -aG docker`）
    - 启停系统服务（如 `systemctl start docker`）
    - 修改文件权限或属主（如 `chmod`/`chown` 系统目录）

  确认时须向用户展示：① 拟执行的具体命令 ② 变更影响范围 ③ 不执行的后果。用户可选择：确认执行 / 拒绝并手动处理 / 跳过（接受相应功能受限）。
  **以下操作不视为系统环境变更，无需单独确认**：Docker 容器内操作（`docker run`/`docker build`/`docker cp` 等产生的容器内变更）、Skill 工作目录下的文件读写（报告、Dockerfile、采集产物等）。

- **有证据才判定**：所有失败判定都必须附证据，失败前必须先检索 `references/build_knowledge_reference.md`。检索该文件时按「检索协议（3 步）」：先 `grep -n "^## 检索目录"` 读目录区选关键词，再 `grep -n "<关键词>"` 定位条目，只读该条目，禁止全文读取。

- **批量调度边界**：已配置并验证可用、可被控制器独立调用的 Worker Adapter 时，批量模式只能由 `scripts/batch_migrate.py` 创建和管理 Worker ；无可用适配器时，只能按「执行策略选择」经用户确认降级或暂停。每个 Worker 在运行期间只绑定一个镜像任务和一个短生命周期执行单元（Agent CLI 进程）；任务结束、失败、超时或取消后，该执行单元必须退出，控制器完成报告校验后该 Worker 才能处理下一个任务。不得自行将多个镜像交给同一执行单元处理，也不得自行创建跨任务执行单元。

## 全局执行红线

- **阶段记录与恢复**：若已存在该任务的完整阶段记录文件，则直接跳过；若仅有中间阶段记录，则从"最后一个完整阶段"之后继续；单任务超过 `WORKER_STALL_TIMEOUT_MIN` 且 stdout/stderr、阶段记录、任务运行记录、BuildKit 状态与任务容器状态均无变化，标记为 `status=FAILED` 且 `failure_reason=STALLED`。任务 Agent 必须把阶段、测试容器及 Docker 动态分配的实际端口持续写入 `task-execution-status.json`。
- **并发输出隔离**：并行任务的 Worker 仅可写入各自的任务私有目录；批次状态、汇总报告和知识库在任务完成后串行写入。这是目录与文件的归属约束，不限制任务在其私有目录内记录构建、测试和诊断证据。

## 执行质量约束

- **warning 记录最小字段**：必须记录证据位置、影响、已执行动作、后续要求；无证据不得改写
- **失败前证据最小集**：必须记录失败命令与退出码、关键日志、尝试次数、检索章节、失败理由；无证据不得改写
- **流程性失败原因**（用于门禁阶段和执行中断判定，如超时、重试超限、无进展等）：
    - `TIMEOUT`（超时）
    - `EXCEEDED_ATTEMPTS`（重试次数超限）
    - `NO_ARM64_SUPPORT`（无 ARM64 支持，需提供 manifest 或同等平台证明）
    - `STALLED`（长时间无进展）
    - `ARCH_BLOCKED`（启动门禁判定当前环境不能执行 ARM64 构建；**仅限门禁阶段使用**，不得在场景阶段执行中使用）
- **技术性失败原因**：场景阶段执行中还可能产生技术性失败原因（如 `PROPRIETARY_X86_SO`、`VERSION_INCOMPATIBILITY` 等），完整枚举见 `references/build_knowledge_reference.md` 附录「failure_reason 枚举」。报告 `failure_reason` 字段从该完整枚举中取值。

***

## 整体流程

> **迁移场景选择** → **批量分流判断** → **执行策略选择** → **启动门禁检查** → **操作准备** → **注入任务上下文信息** → **场景阶段执行** → **报告生成与知识沉淀**

批量任务的受理、统一前置门禁、参数确认、控制器调度与恢复流程见 [references/batch_migration.md](references/batch_migration.md)。批量 Worker 接收控制器编译的单任务计划后，仍遵守本文件的单镜像迁移规则与上述全局红线。

## 迁移场景选择

**信息不足时**：必须以交互方式提示用户按"最小输入清单"补齐信息；在信息补齐前，不得推测路径、凭据或镜像标签。

最小输入清单：

- 必填：待迁移镜像（可多镜像）与目标输出镜像名 + 镜像tag
- 条件必填：依赖获取计划。逐项记录源镜像、FROM 基础镜像、构建阶段镜像/缓存、软件包源、测试镜像的本地/远程来源和端点；远程来源还须确认认证已经由 Docker credential helper、docker login 或 CI Secret 安全配置。不得收集或记录明文凭据。
- 场景必填（二选一）：
    - 有 Dockerfile 场景：Dockerfile 路径 + 构建上下文路径
    - 无 Dockerfile 场景：已采集产物路径（manifest/history/layer）；若未提供采集产物，需提供可访问源镜像以便自动采集

**信息充分时**：

- 存在可访问的 Dockerfile 和源码 → 读取 `references/dockerfile_migration.md`，执行 阶段 1–5
- 无 Dockerfile，且已提供采集产物或可访问源镜像（用于自动采集）→ 读取 `references/image_reconstruction.md`，执行 阶段 1–6

场景选择优先级：若同时提供 Dockerfile/源码与采集产物，默认优先走 `references/dockerfile_migration.md`；仅在 Dockerfile 不可访问或无法形成可用构建上下文时，转入 `references/image_reconstruction.md`。

***

## 批量分流判断

迁移场景选择完成后，必须按以下条件判断是否进入批量流程：

| 条件 | 流程 |
| --- | --- |
| 用户提供了 **2 个及以上** 待迁移镜像，或提示‘多个’、‘批量’、‘全部’等且检查出来镜像数量>1 | **必须进入批量流程**，读取 [references/batch_migration.md](references/batch_migration.md) |
| 仅 1 个待迁移镜像| 单镜像流程，按选定场景文件执行 |

> **关键**：当用户提供多个镜像时，**必须先按批量需求受理**，读取批量参考文件并检查 Worker 适配能力，不得直接逐个串行走单镜像流程。**进入批量受理不等于必须立即启动控制器**。
>
> - **存在可用 Worker Adapter**：该类型已在 `agent.adapters` 中配置，实现可加载、CLI/API 可被控制器独立调用且环境验证通过时，**必须由 `scripts/batch_migrate.py` 执行批量迁移**；不得绕过统一门禁、依赖预检或 Worker 调度。
> - **当前 Agent 未适配或仅支持交互**：不得假设其子 Agent 接口能被 Python 控制器调用，也不得仅因当前 Agent 陌生就跳过控制器；先探测其他已配置的 Worker Adapter，当前受理 Agent 与 Worker 不必是同一工具。
> - **所有候选均无可用 Adapter**：展示实际探测结果与缺失能力，请用户选择配置/安装适配器、暂停，或明确确认降级到当前环境的子 Agent / 串行执行。降级须记录原因、用户确认证据及执行策略，仍统一完成批次门禁、依赖检查、输出隔离和汇总；不得静默降级。

***

## 执行策略选择

批量流程中，**必须** 按以下优先级确定 Worker 执行方式，并将结果记录到 `agent_preference` 字段。脚本控制器的迁移执行与 Worker 派发仅在已配置的 Adapter 实现可加载、其 CLI/API 可被独立调用且环境验证通过时启动（`--prepare-intake` 仅生成配置和受理 Prompt，不证明 Worker 可用）：

| 优先级 | 策略 | 条件 | 执行动作 |
| --- | --- | --- | --- |
| 1 | **用户指定 Agent** | 用户在确认时明确指定了 Agent 二进制文件路径或类型（如 `opencode`、`devkitai`） | 使用或安装后使用用户指定的 Agent → 调用脚本控制器 |
| 2 | **同Agent工具优先 + 探测本机 Agent** | 用户未指定 | 先判断当前会话所在的 Agent 是否支持独立调用（能被py脚本以本地 CLI 进程或 API 调用），支持则 Worker 使用此 Agent；不支持或无法确认时按 `agent.adapters` 声明顺序（`opencode` → `devkitai` → 其他）探测首个可独立调用的 Agent → 调用脚本控制器 |
| 3 | **使用子 Agent** | 已探测无可用 Worker Adapter，用户明确同意降级，且当前环境支持子 Agent 调度 | 通过子 Agent 接口派发 Worker，每个子 Agent 独立会话、独立工作目录；**不调用脚本控制器** |
| 4 | **串行执行** | 已探测无可用 Worker Adapter，也无子 Agent 支持，且用户明确同意降级 | 当前会话顺序执行每个任务，`WORKER_COUNT` 强制为 1；**不调用脚本控制器** |

**宿主同工具优先（优先级 2 的第一步）**：即使用户没有指定 Worker，也**不得**默认使用 `agent.default_type`。判断分两步：

1. **确认当前会话运行在哪个 Agent**（如 `devkitai`、`opencode`）。
2. **确认该 Agent 支持独立调用**：存在可被py脚本直接启动的 CLI 可执行文件，或提供可调用的 API（如 DevKitAI 的 `base_url`），且该类型已在 `agent.adapters` 中声明。

两步都满足时 Worker 使用同名类型，并把该类型写入确认记录 `agent_preference`。例如当前会话是 `devkitai`、本机同时装有 `opencode` 且 devkitai 服务可达 → Worker 用 `devkitai`。当前会话所用的 Agent 只能交互、无法被控制器独立调用时**不得**选它，改为按 `agent.adapters` 声明顺序探测，并把首个可独立调用的类型写入 `agent_preference`。

- 判断依据采用可验证证据：进程命令行与工具自身环境变量（如 `DEVKITAI_*`、`OPENCODE_*`）确认宿主 Agent 身份；CLI 可执行文件可运行、或 API 端点可达，确认其可被独立调用。部署可用环境变量 `HOST_AGENT_TYPE=<agent.adapters 键名>` 直接声明宿主 Agent。
- **禁止猜测**：不得依据模型自述、品牌名或界面外观判断"用户使用的是哪个 CLI"；证据不足且用户未指定时必须交互询问用户，不得直接套用默认值。

**CLI 探测步骤**（优先级 2 中无法确认宿主工具时执行）：

```bash
# 探测 opencode CLI
which opencode 2>/dev/null && opencode --version
# 探测 devkitai CLI
which devkitai 2>/dev/null && devkitai --version
```

> ⚠️ **禁止假设 CLI 不存在**：在未执行探测前，不得判断「本机没有 Agent CLI」。必须先执行探测命令，根据探测结果决定策略。探测结果（CLI 路径、版本、可用性）必须在回复中展示；确认记录的 `agent_preference` 只写 Agent 类型（即 `agent.adapters` 的键名），不得写入路径或版本。
>
> **禁止自行降级**：存在已配置且验证可用的 Worker Adapter（CLI 或 API）时，必须使用控制器，不得降级。仅发现 CLI 可执行文件或当前环境有子 Agent 能力，不代表已完成适配。所有候选均验证不可用时，展示证据并取得用户明确同意后，才允许降级到子 Agent（优先级 3）或串行（优先级 4）；用户指定的 Worker 不可用时不得擅自更换，须请求用户重新选择。
>
> ⚠️ **禁止绕过批量控制器**：当使用优先级 1/2（有可用 Worker Adapter）时，批量迁移**必须** 通过 `scripts/batch_migrate.py` 控制器执行，不得自行逐个调用单镜像流程、跳过门禁检查、或绕过 Worker 调度。优先级 3/4 直接在当前环境中执行，不经过脚本控制器。
>
> ⚠️ **同工具 Worker LLM 模型与密钥对齐（当当前环境与 Worker CLI 为同一 Agent 工具时）**：若当前运行环境与选定的 Worker CLI 为同一工具（例如同为 OpenCode），子进程默认读取的全局配置模型可能与当前会话使用的模型不一致（例如当前会话使用有密钥的 `g4`，而 CLI 默认落入无密钥的 `d4`）。在调用控制器前，**必须** 主动检查并确保 `<run-dir>/config/batch-migration.yaml` 中 `agent.adapters.<selected>.command` 的模型参数（如 `--model <当前模型>`）或该 CLI 工具的配置文件与当前正在使用的可用 LLM 模型一致；若为不同 Agent 工具，检查目标 Worker CLI 默认配置的 LLM 是否可用，不可用或无法确认时提示用户确认其模型及密钥已正确配置。

**子 Agent / 串行降级**（优先级 3 / 4）：当实际探测无可用 Worker Adapter 且用户明确确认降级时，不调用脚本控制器执行迁移。优先级 3 通过子 Agent 接口为每个任务创建独立子 Agent，子 Agent 接收 `task-execution-plan.json`，在隔离工作目录中执行单镜像迁移，遵守本 Skill 的全部规则；尽量使生成的文件结构与脚本控制器执行时一致。优先级 4 在当前会话顺序执行每个任务（`WORKER_COUNT` 强制为 1）。脚本控制器不实现优先级 3/4。第三方接入时，在 `agent.adapters.<名称>` 下声明 `implementation` 即可，无需修改控制器：标准 CLI 用 `implementation: command` 并填写 `command`；专属协议用 `implementation: 模块名:类名`，模块须位于 `agent.adapter_extension_dir` 授权目录。

***

## 启动门禁检查

所有门禁按顺序执行，每个门禁记录「输入、检查结果、后续决策」并注入任务上下文。任一门禁未通过时不得进入后续阶段。

### 1. 输入与配置

| 检查     | 通过条件                                                     | 未通过时                                                     |
| -------- | ------------------------------------------------------------ | ------------------------------------------------------------ |
| 任务输入 | 场景已在迁移场景选择中确定，输入信息齐备                     | 请求缺失信息，不推测路径或凭据                               |
| 配置文件 | `--prepare-intake` 时自动生成到 `<run-dir>/config/batch-migration.yaml`；用户确认/微调后生效；不含未替换的 `<...>` | 按 `references/config_reference.md` 的参数说明补齐配置后重试 |
| 隔离模式 | `AIRGAP_MODE=true` 时已配置内网源                            | 停止公网访问动作并请求补充配置                               |

> 批量配置的逐字段说明与默认值见 `templates/batch-migration-config.example.yaml`（生成时按本机资源渲染并保留注释）；通用参数见 `references/config_reference.md`。

### 2. Docker、架构与磁盘

检查 Docker CLI、daemon 和构建权限，生成 `DOCKER_CTX`。检查 `uname -m`、Buildx 和 binfmt/QEMU，生成 `ARCH_COMPAT`：

| 值         | 含义                                                         |
| ---------- | ------------------------------------------------------------ |
| `full`     | ARM64 原生环境                                               |
| `emulated` | x86_64 + Buildx + QEMU                                       |
| `noemu`    | x86_64 + Buildx，但未确认 QEMU；须执行一次最小 ARM64 探测构建验证，仅当探测构建成功后方可继续 |
| `blocked`  | 当前环境不能执行 ARM64 构建                                  |

`blocked` 时的处置：

- `dockerfile_migration + blocked`：经用户确认可只执行 阶段 1–3；状态标记为 `FAILED` 且 `failure_reason=ARCH_BLOCKED`，`notes` 中注明"架构受限，仅完成阶段 1–3 分析，未执行构建与验证"。不得写成迁移成功。
- `image_reconstruction + blocked`：停止本地重构构建，提示切换到可用的 ARM64 或模拟构建机；可在当前环境继续完成采集与分析（阶段 1–2），状态标记为 `FAILED` 且 `failure_reason=ARCH_BLOCKED`，`notes` 中注明"架构受限，仅完成阶段 1–2 采集分析，未执行重构构建"。不得写成迁移成功。

对每个独立任务检查可用磁盘空间；低于 `MIN_DISK_SPACE_GB` 时按 `references/build_knowledge_reference.md` 23 节清理并复查。

### 3. Registry 与镜像源

仅探测依赖获取计划中声明且任务实际会访问的 Registry/镜像端点，生成 `NETWORK_CTX`；不得默认探测 Docker Hub、公司 Registry 或其他未声明服务。对同一依赖存在多个已许可候选来源时，按计划顺序探测并记录每次结果和最终选用来源；应在派发 Worker 前完成探测、汇总并与用户确认：

| 响应                                              | 判定                                                         |
| ------------------------------------------------- | ------------------------------------------------------------ |
| `200` 或 `401`                                    | 可达（`401` 表示需要认证）                                   |
| `301/302`                                         | 继续验证跳转目标                                             |
| `manifest unknown` / `not found` / `name unknown` | 镜像不存在：必须暂停并交互提示用户确认镜像名和 tag，或提供替代镜像；未确认前不得继续迁移 |
| 超时 / 连接失败 / 持续 `5xx`                      | 不可达                                                       |

探测对象：仅限本次任务依赖获取计划中列出的源镜像 Registry、构建/测试镜像 Registry，以及用户明确确认可访问的备用镜像站。

```yaml
NETWORK_CTX:
  dockerhub_official: reachable | unreachable
  dockerhub_web: reachable | unreachable
  internal_registries: {"<registry>": reachable | unreachable}
  primary_mirror: "<url>" | null
  mirrors_checked: []
```

> 不要把镜像站路径拼接规则当作通用事实；只有在目标镜像站已验证支持该路径时才改写镜像名。每次来源切换均须记录原始引用、候选端点、探测时间、脱敏结果、最终镜像 tag/digest 或包版本，并写入任务外部服务证据和迁移报告，保证后续复检。

### 4. 软件包源

仅探测 Dockerfile 或采集结果实际使用的软件源，记录三种状态：`2xx/3xx`（可达）、`401/403`（受限）、不可达。遇到未列出的源时同样按此三种状态记录。

```yaml
NETWORK_CTX.package_sources:
  ubuntu: reachable | restricted | unreachable | not_used
  debian: reachable | restricted | unreachable | not_used
  ubuntu_ports: reachable | restricted | unreachable | not_used
  pypi: reachable | restricted | unreachable | not_used
  npm: reachable | restricted | unreachable | not_used
  maven: reachable | restricted | unreachable | not_used
```

> 官方源经重试仍不可达时，才按 `references/config_reference.md` 的已配置备用源替换；在执行记录中保留原始源、探测证据和替换结果。

### 5. 构建容器网络与代理

> **为什么单独探测**：宿主机和 Docker daemon 用宿主机网络栈解析 DNS，因此 `docker pull` / `docker manifest inspect` 可能正常；但 `docker build` 的 `RUN` 步骤（`pip install` / `npm install` / `apt-get`）运行在独立的容器网络命名空间，DNS 解析器（daemon.json 的 `dns`）在该命名空间的网络路径上未必可达，会导致 `Errno -3 Temporary failure in name resolution`，而 `docker pull` 仍成功。本探测用于在门禁阶段就确定构建时该用哪种网络模式与代理，避免在阶段 4/5 才发现构建容器无法出网。

**第 1 步：探测默认 bridge 网络的 DNS 是否可用**。用一个任意基础镜像（优先复用任务已 pull 的镜像，避免额外拉取）在默认网络下解析一个外部域名：

```bash
# 复用已有镜像，不指定 --network（即默认 bridge），尝试解析域名
docker run --rm <ANY_LOCAL_IMAGE> \
  sh -c 'getent hosts mirrors.aliyun.com >/dev/null 2>&1 || nslookup mirrors.aliyun.com >/dev/null 2>&1' \
  && echo BRIDGE_DNS_OK || echo BRIDGE_DNS_FAIL
```

> 选用镜像必须自带 `getent` 或 `nslookup`（Debian/Ubuntu/Alpine 均可）。若解析成功记 `BRIDGE_DNS_OK`，无需额外处理。

**第 2 步：DNS 失败时确认 `--network=host` 可恢复出网**（构建命令支持，宿主机网络已验证可达）：

```bash
docker run --rm --network=host <ANY_LOCAL_IMAGE> \
  sh -c 'getent hosts mirrors.aliyun.com >/dev/null 2>&1 || nslookup mirrors.aliyun.com >/dev/null 2>&1' \
  && echo HOST_NET_OK || echo HOST_NET_FAIL
```

- `HOST_NET_OK` → `BUILD_NET_MODE=host`，构建命令注入 `--network=host`。
- `HOST_NET_FAIL` → 宿主机 netns 也无法解析，说明环境整体断网；转「第 3 步代理探测」或按 `EXTERNAL_SERVICE` 暂停并交互提示用户。

**第 3 步：探测是否需要走代理**。仅当上述任一网络模式下「能解析域名但连接被重置/超时」、或宿主机本身只能经代理出网时执行：

```bash
# 检查宿主机是否已配置出网代理（不向用户暴露明文密码）
env | grep -iE '^(http_proxy|https_proxy|no_proxy)='
# 用探测到的代理验证连通性（代理地址需用户确认；daemon.json 的 http-proxy 只作用于 docker daemon，不注入构建容器）
curl -sS -x <proxy_url> -o /dev/null -w '%{http_code}' --max-time 10 https://mirrors.aliyun.com/pypi/simple/
```

- 探测到可用代理 → 记录 `BUILD_PROXY=<proxy_url>` 与 `BUILD_NO_PROXY`，构建时通过 `--build-arg HTTP_PROXY/HTTPS_PROXY/NO_PROXY` 注入；**代理地址必须经用户确认后方可使用**。
- 无可用代理且断网 → 暂停并交互提示用户："构建容器无法出网（DNS 解析失败且宿主机网络/代理均不可用），请提供可达的代理或修复容器网络后继续；若无法修复网络，可选择离线依赖兜底（见下）。" 未确认前不得继续。
- **离线依赖兜底（用户确认网络无法修复时启用）**：当所有网络模式与代理均不可达、且用户明确选择继续时，跳过构建容器内联网，改为在**网络可达的环境**（宿主机若可达，或具备网络的 x86_64/ARM64 机器）预下载全部依赖到构建上下文，构建时 `COPY` 注入：
    - Python：在目标架构环境 `pip download -d <build_context>/wheels -r requirements.txt`（须带 `--platform aarch64 --only-binary=:all:` 或在原生 ARM64 机执行，确保 wheel 架构匹配），Dockerfile 改 `pip install --no-index --find-links=./wheels -r requirements.txt`。
    - Node.js：在目标架构/Node 版本匹配的环境 `npm install`（见 `build_knowledge_reference.md` §8 npm 407 方案 A），`COPY node_modules` 注入。
    - 系统包（apt/yum）：优先从官方 ARM64 镜像 `docker cp` 提取 `.deb`/`.rpm` 后 `dpkg -i`/`rpm -i`，或换用已含所需包的 ARM64 基础镜像。
    - **必须标注 `WARN-OFFLINE-DEPS`**：`impact` 写明"构建容器无法出网，依赖以离线方式注入，未在构建时联网验证最新版本/完整性"，`action_required` 写明"生产部署前须在网络可达环境重新联网安装以获取最新安全补丁，或确认离线依赖版本经安全审核"。此为降级方案，不得标记为标准构建路径。

生成 `BUILD_NET_CTX`，按下表取值：

| 探测结果                          | `BUILD_NET_MODE` | `BUILD_NET_ARG`      | `BUILD_PROXY` | 说明                                   |
| --------------------------------- | ---------------- | -------------------- | ------------- | -------------------------------------- |
| `BRIDGE_DNS_OK`                   | `bridge`         | _（不传 --network）_ | 探测值或空    | 默认 bridge 网络可用，最简方案         |
| `BRIDGE_DNS_FAIL` + `HOST_NET_OK` | `host`           | `--network=host`     | 探测值或空    | 共享宿主机网络栈绕开 bridge DNS 不可达 |
| 上述任一 + 需代理                 | 同上             | 同上                 | `<proxy_url>` | 额外 `--build-arg` 注入代理            |

```yaml
BUILD_NET_CTX:
  build_net_mode: bridge | host        # 构建容器网络模式
  build_net_arg: "--network=host" | "" # 拼入 docker build 的实际参数（bridge 时为空串）
  build_proxy: "<proxy_url>" | null    # 出网代理，需用户确认；null 表示直连
  build_no_proxy: "<no_proxy>" | null  # 代理例外清单
  probe_evidence:                      # 探测证据，写入报告
    bridge_dns: ok | fail
    host_net: ok | fail | skipped
```

> **传递约定**：下游场景阶段执行 `docker build` 时，统一用 `${BUILD_NET_ARG}` 注入网络参数、用 `${BUILD_PROXY_ARGS}` 注入代理 build-arg（见 `references/build_knowledge_reference.md` §20 模板），不在场景文件中重复探测或硬编码。代理值含敏感信息时仅在 `BUILD_NET_CTX` 中记录一次，日志中可脱敏。

***

## 操作准备

门禁全部通过后，先确定固定场景根目录和本次任务目录，再完成工具准备，为场景阶段执行建立操作条件。

### 固定工作目录

容器迁移的固定场景根目录为 `/opt/kunpeng-migration/docker_image_migration`，不得使用用户启动 Skill 时所在的目录，也不得改查 `/opt/huawei/devkit`、`/opt`、`/home` 等其他位置。共享工具包放在 `SCENE_ROOT/packages/`，每次新迁移任务使用 `SCENE_ROOT/tasks/<task-id>/`，任务报告、采集结果和临时文件均放在本次 `WORK_DIR` 内。

首次执行时创建任务目录并进入它：

```bash
SCENE_ROOT=/opt/kunpeng-migration/docker_image_migration
mkdir -p "$SCENE_ROOT/packages" "$SCENE_ROOT/tasks"
WORK_DIR=$(mktemp -d "$SCENE_ROOT/tasks/task-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX") || exit 1
TASK_ID=$(basename "$WORK_DIR")
mkdir -p "$WORK_DIR/collection" "$WORK_DIR/tmp"
cd "$WORK_DIR" || exit 1
```

创建目录后立即将真实的 `TASK_ID` 和 `WORK_DIR` 写入 `TASK_CTX`，后续命令使用这两个已记录的值，不得在每个阶段重复创建任务目录。如果执行器为每条命令启动独立 Shell，则每条命令都必须根据 `TASK_CTX` 重新设置所需变量并进入 `WORK_DIR`，不得依赖上一条命令的环境变量或当前目录仍然存在。恢复已有任务时，不得重新创建任务目录；应复用 `TASK_CTX.task_id`、`TASK_CTX.work_dir` 和 `TASK_CTX.x86_work_dir`，并重新进入已有 `WORK_DIR`。执行用户必须对固定场景目录有写权限；权限不足时明确报错，不自动修改系统权限。

### 工具定位

> **所有采集/分析命令执行前必须完成本步**，否则命令将因找不到可执行文件而失败。

工具包声明唯一来源为本 Skill 的 `assets/migration-plan-tool.json`，实际下载和解压由 `scripts/prepare_tools.py` 执行。不得继续搜索 `/opt/huawei/devkit`、用户当前目录、其他场景目录或任意版本目录；不得让用户提供内部 `AI_MIGRATION_DIR` 路径，也不得在脚本中手工拼接下载 URL。执行前，`SKILL_DIR` 必须指向当前加载的 `docker-image-migration` Skill 根目录的真实绝对路径；若运行环境没有自动提供该变量，应从当前 Skill 文件的实际位置解析后再设置，禁止猜测路径。

```bash
# 在 ARM64 主控端或 x86_64 本机执行；脚本按本机架构选择对应包。
python3 "$SKILL_DIR/scripts/prepare_tools.py"
```

脚本按三级顺序获取原始包：先查全局 TOOLS 手工上传区 `/opt/kunpeng-migration/tools/`（与各场景目录同级，由用户手工创建并上传与 JSON `file_name` 完全同名的 `.tar.gz` 原始包；目录不存在时安静跳过、不报错、不自动创建；TOOLS 中有可用包时优先使用 TOOLS 中的包，脚本对 TOOLS 只读），再查固定 `SCENE_ROOT/packages/`：找到可用工具或可用归档则复用；仍找不到或原包不可用时，读取 JSON 中的完整 HTTPS 地址下载到 `SCENE_ROOT/packages/`，再解压到同级工具目录。已验证可用的解压工具直接复用，不重复解压。网络不可用、缺包或下载失败时，脚本会报出全局 TOOLS 上传路径 `/opt/kunpeng-migration/tools/<file_name>`，请求用户上传原始 `.tar.gz` 包（TOOLS 为手工上传的唯一正式出口）；上传后重新执行即可。依赖下载只写入约定的迁移工作目录，不安装系统软件；安装软件、启停服务或修改系统配置仍须遵守原有确认规则。

`ai-migration` 仍是原预编译可执行文件；所有采集、分析和扫描操作继续通过 `${AI_MIGRATION_DIR}/ai-migration image-migration <subcommand>` 调用。禁止用 Python 直接运行不存在的 `collect.py`、`analyze.py` 等内部脚本。准备结果中的 `tool_dir` 写入 `TASK_CTX.ai_migration_dir`，而不是由用户输入；后续命令使用该绝对路径作为 `AI_MIGRATION_DIR`。如果调用时返回 `Permission denied`，只对固定包目录内的 `ai-migration` 执行 `chmod +x` 后重试，不重新下载、不搜索其他目录。

### x86_64 远程采集机准备

**触发条件**：仅当以下条件同时满足时执行：

1. 当前机器为 ARM64（`uname -m` = `aarch64` 或 `arm64`）
2. 迁移场景需要采集 x86_64 镜像的 manifest + history、采集 layer 或执行 inspect
3. 用户已提供 x86_64 采集机的 SSH 地址

若当前机器为 x86_64，或无需远程采集，**跳过本节**。

远程 x86_64 采集机不自行下载工具包。SSH 连通性确认后，在 ARM64 主控端执行：

```bash
python3 "$SKILL_DIR/scripts/prepare_tools.py" --x86-host "$X86_HOST"
```

脚本在 ARM 主控端按同一三级顺序（全局 TOOLS → `packages/` → JSON 下载）准备 x86 原始包，通过 SCP 传输到 x86 采集机相同的 `SCENE_ROOT/packages/` 路径，并在远端解压。远端工具目录由脚本输出的 `remote.tool_dir` 记录为 `TASK_CTX.x86_ai_migration_dir`。远端采集产物放在 `X86_WORK_DIR=$SCENE_ROOT/tasks/$TASK_ID`，不得写入共享包目录。首次执行远程采集时，先创建本次任务的远端产物目录：

```bash
SCENE_ROOT=/opt/kunpeng-migration/docker_image_migration
TASK_ID="<使用 TASK_CTX.task_id 的实际值>"
X86_WORK_DIR="$SCENE_ROOT/tasks/$TASK_ID"
ssh "$X86_HOST" "mkdir -p $X86_WORK_DIR/collection $X86_WORK_DIR/tmp" || exit 1
```

环境检查（SSH/Docker/磁盘/镜像存在性）及依赖准备细节见 `references/x86_remote_setup_reference.md`；ARM64 + 远程 x86_64 拆分采集流程见 `references/image_collector_cli_reference.md`「拆分采集流程」。

> 远程清理时只删除本任务的采集输出文件（如 `${X86_WORK_DIR}/tmp/layer_<project>.json`），**不要删除共享工具包目录**，后续 inspect 和 docker cp 仍需使用。

***

## 注入任务上下文信息

门禁检查与操作准备完成后，控制器必须将已确认输入编译为任务私有的 `task-execution-plan.json` 并下发给 Worker。计划须包含专属 builder、实际 Dockerfile/构建上下文、已选依赖来源、构建命令和验证要求。Worker 只执行该计划并写本任务工件；不得重新执行来源预检、重新选择来源或读取全局 Skill/参考文件后才开始构建。主 Skill 的全局边界由控制器在计划编译时落实。

```yaml
TASK_CTX:
  config_path: references/config_reference.md
  tool_manifest: assets/migration-plan-tool.json
  scene_root: /opt/kunpeng-migration/docker_image_migration
  task_id: "<TASK_ID>"
  work_dir: "<WORK_DIR>"  # 本次任务目录：scene_root/tasks/<task-id>
  x86_work_dir: "<X86_WORK_DIR>"  # 仅远程采集时存在，与主控端使用相同 scene_root/tasks/<task-id>
  ai_migration_dir: "<AI_MIGRATION_DIR>"  # 从准备脚本输出读取，不由用户提供
  x86_ai_migration_dir: "<X86_AI_MIGRATION_DIR>"  # 从准备脚本 remote.tool_dir 读取，仅远程采集时存在
  x86_host: "<user>@<host>"  # x86_64 采集机 SSH 地址，仅远程采集时存在
  x86_env: {}  # x86_64 采集机环境检查结果，仅远程采集时存在；字段结构见 references/x86_remote_setup_reference.md「环境检查结果结构」
  network_ctx: "<NETWORK_CTX>"
  build_net_ctx: "<BUILD_NET_CTX>"  # 构建容器网络模式与代理，决定 docker build 的 --network 与代理 build-arg
  docker_ctx:
    docker_available: true | false
    docker_privileged: true | false
    buildkit_enabled: true | false
    arch_compat: full | emulated | noemu | blocked
  collected_data: {}  # 仅 image_reconstruction 使用
  report_dir: "<REPORT_DIR>"
```

***

## 场景阶段执行

1. 按选定场景文件的阶段顺序执行，不跨阶段写最终结论
2. 每个阶段完成后写阶段记录文件，并输出统一日志：`[{worker_id}] 阶段 {阶段} DONE target={target} elapsed={seconds}s`
3. 单镜像模式由当前会话执行一个任务；批量模式按执行策略派发 Worker：
    - **Agent CLI 策略**（优先级 1/2）：调用脚本控制器，控制器启动 Agent CLI 进程（如 `opencode run`），每个进程只处理其 Prompt 中指定的唯一任务。控制器在进程退出并校验任务报告后，才可为下一任务创建全新进程；不得复用旧进程。
    - **子 Agent 策略**（优先级 3）：通过子 Agent 接口创建独立子 Agent，每个子 Agent 只处理一个任务。子 Agent 完成并校验报告后，才可为下一任务创建新子 Agent。不经过脚本控制器。
    - **串行策略**（优先级 4）：当前会话顺序执行每个任务，不创建新进程或子 Agent；此时 `WORKER_COUNT` 强制为 1。不经过脚本控制器。
4. 批量 Worker 仅可写入各自的任务私有路径 `tasks/<task_id>/` 与 `<run-dir>/dockerfiles/<task_id>/`：Dockerfile 和决策表按单镜像布局放在 `<run-dir>/dockerfiles/<task_id>/`，无 Dockerfile 场景的采集产物和分析结果放在 `tasks/<task_id>/analysis/`，离线提取的内网资源放在 `tasks/<task_id>/build_context/offline_resources/`（如有），报告放在 `tasks/<task_id>/build_reports/<task_id>.json`；控制器复制的原始构建上下文位于 `tasks/<task_id>/build_context/`；该目录同时是批量 Docker build context。Worker 将用户输入文件视为只读；生成的 ARM64 Dockerfile 归档在 `<run-dir>/dockerfiles/<task_id>/Dockerfile.arm64`，并须同步到 `build_context/Dockerfile.arm64` 后由 BuildKit 使用。镜像重构场景的离线资源（如有）位于 `build_context/offline_resources/`，Dockerfile 内 COPY 路径必须相对于该 build context 可解析。阶段记录、Agent stdout/stderr 和构建/启动/功能验证证据分别放在 `stages/`、`logs/`、`validation/`。`analysis/` 专供无 Dockerfile 场景的采集和分析，不与通用验证证据目录合并。共享状态、批次汇总和知识库由控制器串行、加锁、原子写入。
5. 告警处理、重试、超时、失败判定和会话恢复统一遵守 `SKILL.md`；批量重试必须创建全新执行单元（新 CLI 进程或新子 Agent）。
6. 失败判定遵循"有证据才判定"（见核心原则）；`NO_ARM64_SUPPORT` 需提供 manifest 或同等平台证明

***

## 报告生成与知识沉淀

1. **阶段内记录证据**：每个阶段完成后，记录关键命令、输出路径、失败重试信息

2. **单项目报告落盘**：批量任务结束后立即按场景模板写入 `tasks/<task_id>/build_reports/<task_id>.json`，不得延后到本次运行结束；批量 Worker 的 `task_id` 对应报告字段 `project`。

3. **状态一致性自检**：

    - `status=SUCCESS` 必须满足 `build_status=success` 且 `test_status ∈ {pass, skip}`（`skip` 时必须在 `notes` 中说明跳过原因和剩余风险）
    - `status=SUCCESS` 必须包含真实启动验证结果 `startup_status=ok`（即不覆盖 ENTRYPOINT/CMD 后容器仍存活）；`startup_status` 缺失或为 `crash` 时不得标记 SUCCESS
    - `status=FAILED` 必须包含 `failure_reason`（从流程性失败原因或技术性失败原因枚举中取值），并在 `notes` 写清失败证据与边界
    - `test_status` 取值：`pass`（验证通过）、`fail`（验证失败）、`skip`（跳过验证，须说明原因）
    - `startup_status` 取值：`ok`（真实启动验证通过）、`crash`（启动崩溃，按 `references/build_knowledge_reference.md` 第 21 节层次 0 崩溃处理流程修复）、`skip`（跳过启动验证，须说明原因）

4. **批次汇总与知识沉淀**

    - 全部项目完成后统一汇总写入 `build_reports/summary.json`
    - 知识沉淀条件：修复同时满足以下三项时进入知识沉淀流程——(1) `status=SUCCESS`；(2) 修复方式在 `references/build_knowledge_reference.md` 中无已有记录（即 NOVEL）；(3) 具备复用价值（适用于同类型镜像或通用构建场景）
    - 未经用户确认，不直接改写知识库

> 报告字段结构以场景模板为准：`templates/dockerfile_migration_report_template.md` 与 `templates/image_reconstruction_report_template.md`。批量模式还必须满足控制器对 `tasks/<task_id>/build_reports/<task_id>.json` 的目标镜像、ARM64 架构、构建、启动、测试状态及动态端口记录的校验。