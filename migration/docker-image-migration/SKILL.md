---
name: docker-image-migration
description: >-
  docker-image-migration Skill 主调度文件。用于将 x86_64 Docker 镜像迁移到 linux/arm64（鲲鹏）环境，覆盖有 Dockerfile 的直接迁移与无 Dockerfile 的镜像逆向重构两类场景。负责场景选择、启动门禁、受控并发、构建与运行验证、知识沉淀及中断恢复。不适用范围：Windows 容器迁移、非 Docker 场景（裸机或 VM）、仅需人工替换单行 `FROM` 的极简任务、history 完全不可读且镜像不可运行的场景。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# Docker 镜像 X86 到 Kunpeng 迁移主控 Skill

将 x86_64 Docker 镜像迁移到 linux/arm64（鲲鹏）平台。两条路径：**有 Dockerfile**（源码重建）→ [references/dockerfile_migration.md](references/dockerfile_migration.md)；**无 Dockerfile**（镜像逆向重构）→ [references/image_reconstruction.md](references/image_reconstruction.md)。

## 快速开始（场景决策树）

```text
1. 待迁移镜像 ≥ 2 个，或用户说"多个/批量/全部"且镜像数 > 1
   → 批量流程：读 references/batch_migration.md（先受理预检，不得直接逐个串行）
2. 仅 1 个镜像，有可访问的 Dockerfile + 源码
   → 读 references/dockerfile_migration.md，执行阶段 1–5
3. 仅 1 个镜像，无 Dockerfile（有采集产物或可访问源镜像）
   → 读 references/image_reconstruction.md，执行阶段 1–6
4. 同时提供 Dockerfile 与采集产物 → 默认走 dockerfile_migration.md，
   仅在 Dockerfile 不可访问时转入 image_reconstruction.md
```

信息不足时按下方「迁移场景选择」的最小输入清单交互补齐，不得推测路径、凭据或镜像标签。

**执行环境注意（Agent CLI / 非交互模式）**：见「执行环境适配」一节。opencode 等工具需 `--auto` 或权限配置，否则固定目录访问会被自动拒绝导致任务中断。

***

## 核心红线

1. **单一事实来源**：全局调度、告警和失败规则以本文件为准；场景文件只定义该场景特有的阶段和动作。
2. **非侵入式探测**：不在 x86_64 机器上执行系统级变更；需要运行 x86_64 容器的采集/扫描统一通过场景包仓（或全局 TOOLS 来源）解压目录中的 `ai-migration` 预编译二进制经 SSH 远程调用（`${AI_MIGRATION_DIR}/ai-migration image-migration <subcommand>`），**不用 `python3` 直接运行脚本**。唯一例外（Docker fallback）：任务计划/TASK_CTX 未提供工具路径且用户已确认时，可用 `docker inspect/history/create/cp` 完成基础配置与业务目录采集，必须在报告 `warnings` 记录 `WARN-DOCKER-FALLBACK` 及原因；该 fallback 不提供 layer/env/layout 深度采集能力，缺失时按 `LAYER_NOT_COLLECTED` / `LAYOUT_NOT_COLLECTED` 如实降级。
3. **系统环境变更确认**：任何对宿主机（ARM64 主控端或 x86_64 远程采集机）系统环境的变更——安装/升级系统软件包或语言运行时、修改系统配置文件、添加用户/用户组、启停系统服务、修改系统目录权限属主——**执行前必须交互式请求用户确认**，展示：① 拟执行命令 ② 变更影响 ③ 不执行的后果。Docker 容器内操作和 Skill 工作目录下的文件读写**不视为**系统环境变更，无需单独确认。
4. **有证据才判定**：所有失败判定必须附证据。失败前必须先检索 `references/build_knowledge_reference.md`，检索协议（3 步）：`grep -n "^## 检索目录"` 读目录区选关键词 → `grep -n "<关键词>"` 定位条目 → 只读该条目，**禁止全文读取**。仅当"检索无可用方案"或"已按方案尝试仍失败"才允许写 `FAILED(...)`。
5. **失败原因枚举**：流程性原因 `TIMEOUT` / `EXCEEDED_ATTEMPTS` / `NO_ARM64_SUPPORT`（需 manifest 或同等平台证明）/ `STALLED` / `ARCH_BLOCKED`（仅限门禁阶段）；技术性原因（如 `PROPRIETARY_X86_SO`）从 `references/build_knowledge_reference.md` 附录枚举取值。
6. **记录最小字段**：warning 须记录证据位置、影响、已执行动作、后续要求；失败须记录失败命令与退出码、关键日志、尝试次数、检索章节、失败理由。无证据不得改写。
7. **阶段记录与恢复**：已有完整阶段记录文件则跳过；仅有中间记录则从最后一个完整阶段后继续。单任务超过 `WORKER_STALL_TIMEOUT_MIN` 且 stdout/stderr、阶段记录、任务运行记录、BuildKit 状态与任务容器状态均无变化 → 报告写 `status=FAILED`、`failure_reason=STALLED` 和真实证据。任务 Agent 必须把阶段、测试容器及 Docker 动态分配的实际端口持续写入 `task-execution-status.json`。不得改写或伪造 Worker 报告。
8. **并发输出隔离**：并行 Worker 仅可写入各自任务私有目录；批次状态、汇总报告和知识库在任务完成后串行写入。
9. **批量调度边界**：已配置并验证可用的 Worker Adapter 存在时，批量只能由 `scripts/batch_migrate.py` 创建和管理 Worker；无适配器时只能按「执行策略选择」经用户确认降级或暂停。每个 Worker 只绑定一个镜像任务和一个短生命周期执行单元（Agent CLI 进程）；任务结束、失败、超时或取消后该执行单元必须退出。

## 执行环境适配（Agent CLI / 非交互模式）

- **固定目录权限**：场景根目录 `/opt/kunpeng-migration/docker_image_migration` 位于会话工作目录之外。opencode 等带权限沙箱的 CLI 会触发 `external_directory` 权限请求，非交互（`run`）模式下自动拒绝会导致任务中断。解决方式：以 `opencode run --auto` 启动 Worker，或在 `opencode.jsonc` 配置 `"permissions": [{"action": "external_directory", "resource": "/opt/kunpeng-migration/*", "effect": "allow"}, {"action": "edit", "resource": "/opt/kunpeng-migration/*", "effect": "allow"}]`。
- **权限被拒 ≠ 用户拒绝任务**：收到 permission rejected 时不得立即放弃整个任务；先判断能否改用允许的方式完成（如经工作目录中转）；确实无法绕过时，报告具体被拒操作和影响并等待用户/控制器处理。
- **非交互确认规则**：无法交互确认时，仅当任务计划（`task-execution-plan.json` 或用户预授权）已包含该决策才可继续，并在报告 `notes` 记录"非交互模式，依据预授权执行"；未预授权的确认点（系统变更、host 网络、测试豁免等）必须停止并如实报告，不得默认放行。
- **临时文件位置**：所有中间产物（rootfs 导出、解包、探测输出）放在 `WORK_DIR/tmp/`，不写系统 `/tmp`。

***

## 迁移场景选择

最小输入清单：

- **必填**：待迁移镜像（可多镜像）与目标输出镜像名 + tag
- **条件必填**：依赖获取计划——逐项记录源镜像、`FROM` 和 `COPY --from` 镜像、构建阶段镜像/缓存、BuildKit 运行镜像、工具包、软件包源、测试镜像及服务的本地/远程来源和实际端点；远程来源确认认证已由 credential helper、docker login 或 CI Secret 安全配置，不得收集或记录明文凭据
- **必填**：验证要求、测试依赖和数据、运行权限及网络限制——明确命令、预期结果与超时；无依赖或数据也须明确声明；可选测试如需跳过须用户确认并记录风险
- **场景必填（二选一）**：Dockerfile 路径 + 构建上下文路径；或已采集产物路径（manifest/history/layer），无采集产物时提供可访问源镜像以便自动采集

***

## 批量分流判断

| 条件 | 流程 |
| --- | --- |
| 用户提供 ≥ 2 个镜像，或说"多个/批量/全部"且检查出镜像数 > 1 | **必须进入批量流程**，读 [references/batch_migration.md](references/batch_migration.md) |
| 仅 1 个镜像 | 单镜像流程，按选定场景文件执行 |

关键约束：提供多个镜像时必须先按批量需求受理并检查 Worker 适配能力，不得直接逐个串行走单镜像流程；**进入批量受理不等于立即启动控制器**。存在可用 Worker Adapter 时必须由 `scripts/batch_migrate.py` 执行，不得绕过统一门禁、依赖预检或 Worker 调度；无可用适配器时展示探测结果，请用户选择配置/安装、暂停或明确确认降级（降级须记录原因、确认证据及执行策略，不得静默降级）。

## 执行策略选择

批量流程中必须按以下优先级确定 Worker 执行方式，结果记录到 `agent_preference`：

| 优先级 | 策略 | 条件 | 执行动作 |
| --- | --- | --- | --- |
| 1 | 用户指定 Agent | 用户明确指定 Agent 二进制路径或类型 | 使用用户指定 Agent → 调用脚本控制器 |
| 2 | 同 Agent 工具优先 + 探测本机 | 用户未指定 | 先判断当前会话 Agent 是否可被 py 脚本独立调用（CLI 或 API），支持则用之；否则按 `agent.adapters` 声明顺序探测首个可独立调用的 → 调用脚本控制器 |
| 3 | 子 Agent | 无可用 Adapter，用户明确同意降级，环境支持子 Agent | 每任务独立子 Agent、独立工作目录；**不调用脚本控制器** |
| 4 | 串行执行 | 无可用 Adapter，无子 Agent，用户明确同意降级 | 当前会话顺序执行，`WORKER_COUNT` 强制为 1；**不调用脚本控制器** |

强制约束：

- **禁止假设 CLI 不存在**：探测前不得判断"本机没有 Agent CLI"。先执行 `which opencode && opencode --version`（及 `devkitai` 等）并展示探测结果；`agent_preference` 只写 Agent 类型（`agent.adapters` 键名）。
- **禁止自行降级**：存在已配置且验证可用的 Worker Adapter 时必须使用控制器。所有候选验证不可用后须展示证据并取得用户明确同意才可降级；用户指定的 Worker 不可用时须请求重新选择。
- **禁止绕过批量控制器**：优先级 1/2 时批量必须通过 `scripts/batch_migrate.py` 执行。
- **同工具模型对齐**：当前环境与 Worker CLI 为同一工具（如同为 OpenCode）时，启动控制器前必须检查并确保 `<run-dir>/config/batch-migration.yaml` 中 `agent.adapters.<selected>.command` 的模型参数与当前可用模型一致；不同工具时确认目标 Worker 默认 LLM 可用。
- 判断宿主 Agent 身份用可验证证据（进程命令行、`DEVKITAI_*`/`OPENCODE_*` 环境变量、CLI 可运行或 API 可达），禁止凭模型自述或界面外观猜测；证据不足且用户未指定时交互询问。

***

## 启动门禁检查

按「只读盘点 → 必要准备 → 真实复检 → 用户确认」执行。允许为完成预检先创建本次工作目录、复用或准备必需工具，但只能按已确认的依赖来源和系统变更授权操作；准备后必须复检受影响项。**全部必需项通过前不得派发 Worker 或开始完整迁移的采集、构建和测试**（门禁所需的受控探测除外）。

### 快速检查清单（单镜像常规场景）

| # | 检查 | 通过条件 |
| --- | --- | --- |
| 1 | 任务输入 | 场景、依赖计划、验证要求齐备（见「迁移场景选择」） |
| 2 | Docker 与架构 | Docker CLI/daemon/构建权限可用；`uname -m` + Buildx + binfmt/QEMU → `ARCH_COMPAT`（`full`/`emulated`/`noemu`/`blocked`，定义见 [preflight_reference.md](references/preflight_reference.md) 第 2 节） |
| 3 | 磁盘 | 覆盖实际 Docker daemon 和 BuildKit 存储位置（不只看 `<run-dir>`），按并发预算核算空间和 inode |
| 4 | 依赖源 | 只检查计划中实际需要的镜像/包源；本地项查存在性与架构，远程项用经许可的真实引用验证；不默认访问任何未声明服务 |
| 5 | 测试闭包 | 测试镜像/服务/工具/数据可用，输出目录可写，端口无冲突；无依赖也明确声明 |

`ARCH_COMPAT=blocked` 时停止构建与验证（详见 preflight_reference.md 第 2 节的部分工作规则）。

### 复杂场景详细规范（按需加载）

出现以下情形时，读取 [references/preflight_reference.md](references/preflight_reference.md) 对应章节执行，本文件不重复：

- **离线/仅内网闭包、OCI 布局验证** → preflight_reference.md「本地闭包与离线」
- **代理与 CA** → preflight_reference.md「代理与 CA」（禁止 `env`/`printenv` 输出明文；控制器拒绝 proxy 字段）
- **host 网络授权** → preflight_reference.md「模式与授权」（须预先授权，`network_modes` 完整匹配）
- **网络分层证据（DNS/TCP/TLS/认证/对象）与四环境采证**（host/image_pull/build/test）→ preflight_reference.md 第 5 节
- **资源/工具/UID-GID/端口/验证契约精细预检** → preflight_reference.md 第 6 节
- **批量 `--preflight-only` 采证与 `probe_evidence` 契约** → preflight_reference.md 第 5 节末尾（可用 `scripts/probe_evidence.py` 生成合规证据）

缺失、未知或无法验证的必需项为门禁 `blocked`（不是已执行失败）；批量预检表现为 `eligible=false` / `ready_for_confirmation=false`，不伪造报告或终态。变更后重新验证受影响项；计划或依赖变化须重算预检指纹并重新确认。

***

## 操作准备

### 固定工作目录

场景根目录固定为 `/opt/kunpeng-migration/docker_image_migration`，不得使用用户启动 Skill 时所在目录，也不得改查其他位置。共享工具包放 `SCENE_ROOT/packages/`，每次任务使用 `SCENE_ROOT/tasks/<task-id>/`：

```bash
SCENE_ROOT=/opt/kunpeng-migration/docker_image_migration
mkdir -p "$SCENE_ROOT/packages" "$SCENE_ROOT/tasks"
WORK_DIR=$(mktemp -d "$SCENE_ROOT/tasks/task-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX") || exit 1
TASK_ID=$(basename "$WORK_DIR")
mkdir -p "$WORK_DIR/collection" "$WORK_DIR/tmp"
cd "$WORK_DIR" || exit 1
```

创建后立即把真实 `TASK_ID` 和 `WORK_DIR` 写入 `TASK_CTX`，后续复用不再重复创建。恢复任务复用已有目录。执行用户对场景目录无写权限时明确报错，不自动修改系统权限。

### 工具定位（所有采集/分析命令前必须完成）

工具包原始包名声明于 `assets/migration-plan-tool.json`（`file_name` 按架构声明），下载和解压由 `scripts/prepare_tools.py` 执行（复用已验证解压工具，按 `/opt/kunpeng-migration/tools/` → `SCENE_ROOT/packages/` 查找，仍缺时按 `AI_MIGRATION_TOOL_VERSION` + `AI_MIGRATION_TOOL_DOWNLOAD_BASE` 拼装 URL 下载——默认值与公式见 [config_reference.md](references/config_reference.md) 第 9 节，可用 `--tool-version` / `--download-base` 覆盖，拼装文件名须与声明 `file_name` 一致；网络不可用或缺包时按提示上传同名 `.tar.gz` 至 `/opt/kunpeng-migration/tools/`）：

```bash
python3 "$SKILL_DIR/scripts/prepare_tools.py"
```

- `SKILL_DIR` 必须指向当前加载的 Skill 根目录真实绝对路径（从当前 Skill 文件位置解析，禁止猜测）；不得搜索 `/opt/huawei/devkit`、用户当前目录或其他版本目录；下载 URL 只能由 `prepare_tools.py` 按上述参数拼装生成，禁止在脚本外手工构造或直接 curl 下载。
- **采集/分析必须用工具链，不得用 `docker inspect`/`docker history` 手工替代**：输出中的 `tool_dir` 写入 `TASK_CTX.ai_migration_dir`，后续以 `${AI_MIGRATION_DIR}/ai-migration image-migration <subcommand>` 调用（子命令速查见 [image_collector_cli_reference.md](references/image_collector_cli_reference.md)）。`Permission denied` 时只对包目录内 `ai-migration` 执行 `chmod +x` 后重试。仅当任务计划/TASK_CTX 未提供工具路径且用户已确认时，才允许核心红线 2 定义的 `WARN-DOCKER-FALLBACK` 兜底。
- 禁止用 Python 直接运行不存在的 `collect.py`、`analyze.py` 等内部脚本。
- 依赖准备只写约定迁移工作目录，不安装系统软件。

### 简单场景快速路径（可选）

同时满足：① `docker history`/`docker image inspect` 证实源镜像为官方公开镜像的 amd64 变体（无业务层、无不透明层、无 COPY 业务文件）；② 目标 arm64 基础镜像（同名变体或映射候选）manifest 已验证存在；③ 非离线、无需 x86 远程采集——可跳过完整采集分析，直接：记录源镜像 Config（Cmd/Entrypoint/Env/User/Workdir）→ 生成仅含配置还原的 Dockerfile → 构建验证 → 报告标记 `[FAST-PATH-PUBLIC-VARIANT]` 并附源镜像 config 与 arm64 基础镜像 manifest 证据。

快速路径**不豁免验证与报告契约**：启动验证仍按场景文件最后阶段执行真实启动检查（不覆盖 ENTRYPOINT/CMD 的 `docker run -d` + 存活检查，交互式 shell 类 CMD 可补 `sleep` 常驻证明）；报告字段按所属场景模板填写（无 Dockerfile 场景 `migration_mode=IMAGE_RECONSTRUCTION`）。不满足任一条件或验证失败时回到完整流程（场景文件阶段 1 起）。

### x86_64 远程采集机准备

**触发条件**（同时满足才执行）：① 当前机器为 ARM64；② 场景需要采集 x86_64 镜像的 manifest/history/layer 或 inspect；③ 用户已提供 x86_64 采集机 SSH 地址。当前机器为 x86_64 或无需远程采集时跳过本节。

```bash
python3 "$SKILL_DIR/scripts/prepare_tools.py" --x86-host "$X86_HOST"
```

脚本在 ARM 主控端准备 x86 原始包并 SCP 至远端相同 `SCENE_ROOT/packages/` 路径；远端 `tool_dir` 记录为 `TASK_CTX.x86_ai_migration_dir`。远端产物放 `X86_WORK_DIR=$SCENE_ROOT/tasks/$TASK_ID`，不写共享包目录。环境检查与拆分采集流程见 [x86_remote_setup_reference.md](references/x86_remote_setup_reference.md) 和 [image_collector_cli_reference.md](references/image_collector_cli_reference.md)「拆分采集流程」。SSH 预检保持只读，不拉取探测镜像，不作未授权系统修改。远程清理只删本任务采集输出，不删共享工具包目录。

***

## 注入任务上下文信息

门禁与用户确认完成后，控制器将已确认输入编译为任务私有的 `task-execution-plan.json` 下发给 Worker（降级模式由实际执行方负责相同边界）。计划须包含专属 builder、实际 Dockerfile/构建上下文、已选依赖来源、构建命令、验证要求、任务级构建网络参数和测试 `validation_network_args`。Worker 遵守计划，不重新执行全局来源预检或自行选择来源；发现新依赖按「场景阶段执行」暂停。

```yaml
TASK_CTX:
  config_path: references/config_reference.md
  tool_manifest: assets/migration-plan-tool.json
  scene_root: /opt/kunpeng-migration/docker_image_migration
  task_id: "<TASK_ID>"
  work_dir: "<WORK_DIR>"
  x86_work_dir: "<X86_WORK_DIR>"          # 仅远程采集时存在
  ai_migration_dir: "<AI_MIGRATION_DIR>"  # 从 prepare_tools.py 输出读取
  x86_ai_migration_dir: "<X86_AI_MIGRATION_DIR>"  # 仅远程采集时存在
  x86_host: "<user>@<host>"
  x86_env: {}                             # 字段结构见 x86_remote_setup_reference.md
  network_ctx: "<NETWORK_CTX>"
  build_net_ctx: "<BUILD_NET_CTX>"        # 已确认的构建网络模式；不保存代理值
  docker_ctx:
    docker_available: true | false
    docker_privileged: true | false
    buildkit_enabled: true | false
    arch_compat: full | emulated | noemu | blocked
  collected_data: {}                      # 仅 image_reconstruction 使用
  report_dir: "<REPORT_DIR>"
```

***

## 场景阶段执行

1. 按选定场景文件的阶段顺序执行，不跨阶段写最终结论；每阶段完成后写阶段记录文件，输出统一日志：`[{worker_id}] 阶段 {阶段} DONE target={target} elapsed={seconds}s`
2. 单镜像模式由当前会话执行一个任务；批量模式按「执行策略选择」派发 Worker——Agent CLI 策略由控制器启动 CLI 进程（如 `opencode run`），每个进程只处理其 Prompt 指定的唯一任务，进程退出并校验报告后才可为下一任务创建全新进程；子 Agent/串行策略不经过脚本控制器
3. 批量 Worker 目录归属：Dockerfile 和决策表放 `<run-dir>/dockerfiles/<task_id>/`；采集产物和分析放 `tasks/<task_id>/analysis/`；离线资源放 `tasks/<task_id>/build_context/offline_resources/`；报告放 `tasks/<task_id>/build_reports/<task_id>.json`；阶段记录、Agent 日志、验证证据分别放 `stages/`、`logs/`、`validation/`。归档 Dockerfile 须同步为 `build_context/Dockerfile.arm64` 后由 BuildKit 使用。用户输入文件只读
4. 批量重试必须创建全新执行单元（新 CLI 进程或新子 Agent）
5. 执行中发现未声明的新依赖、端点、跳转、网络/代理/CA 或测试要求变化时，先暂停受影响任务，不访问或隐式下载；报告证据，更新依赖计划、采集证据并重新预检/确认；与旧快照不兼容时不得强行 `--resume`

***

## 报告生成与知识沉淀

1. **证据先行**：每阶段记录关键命令、输出路径和失败重试信息；未执行的动作不能写为已完成。
2. **单项目报告**：按场景模板立即落盘（批量 Worker 写 `tasks/<task_id>/build_reports/<task_id>.json`，`project` 为 `task_id`），不得延后。Worker `status` 只有 `SUCCESS` / `FAILED`。
3. **成功条件**：`status=SUCCESS` 须同时满足 `build_status=success`、`test_status ∈ {pass, waived}`、真实启动验证 `startup_status=ok`（不覆盖 ENTRYPOINT/CMD 后容器存活）。`waived` 须用户允许并在 `notes` 说明原因和剩余风险（批量还须 `allow_test_skip`）。失败必须含 `failure_reason` 和真实证据。批量控制器还须校验目标镜像、ARM64 架构、构建、启动、测试及动态端口记录。
4. **控制器终态**：六种终态 `SUCCESS`/`FAILED`/`BLOCKED`/`TIMEOUT`/`CANCELLED`/`SKIPPED`，`execution_outcome` 记录策略处理前的原始结果，两者分层记录不得互相反推；完整语义、汇总聚合与中断规则见 [references/batch_migration.md](references/batch_migration.md) 第 7 节和 [批量汇总模板](templates/batch_migration_report_template.md)。未生成 Worker 报告时保留真实终态和原因，不伪造报告。
5. **知识沉淀**：修复须同时满足实际成功（批量还须通过控制器校验）、知识库无已有记录、具有复用价值，才进入沉淀流程；未经用户确认不直接改写知识库。

> 单项目字段以 [Dockerfile 场景报告模板](templates/dockerfile_migration_report_template.md) 和 [镜像重构报告模板](templates/image_reconstruction_report_template.md) 为准。
