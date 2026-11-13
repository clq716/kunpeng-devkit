# 批量镜像迁移

## 1. 适用范围与流程

用户提供多个镜像、要求并行处理，或明确要求批量迁移时，先按本流程受理并检查 Worker 适配能力；用户未确认执行策略前不得开始迁移，也不得自动逐个执行单镜像流程。

> **任务受理** → **执行策略选择** → **统一前置门禁与用户确认** → **受控 Worker 调度** → **单任务执行计划** → **报告校验与批次汇总**
- **控制器**：由 `scripts/batch_migrate.py` 实现，负责安全预检、编译单任务执行计划、创建/监控/回收 Worker 执行单元，以及串行汇总结果。控制器是进程管理器，不是独立 Agent。
- **Worker**：只执行控制器下发的一个 `task-execution-plan.json`，不得重复受理、预检或来源选择。Worker 执行单元可以是 Agent CLI 进程（如 opencode）。

### 1.1 执行策略选择

在派发任务前，**必须** 按 [SKILL.md](../SKILL.md)「执行策略选择」章节的 4 级优先级表和强制约束（禁止假设 CLI 不存在、禁止自行降级、禁止绕过批量控制器、同工具模型对齐）确定 Worker 执行方式，本节不重复。控制器执行迁移的前提是：Worker 类型已在 `agent.adapters` 中配置、实现可加载、CLI/API 可被控制器独立调用且环境验证通过；当前受理 Agent 不必与 Worker 是同一工具。仅有子 Agent 能力或发现可执行文件不等于已完成适配。

> 优先级 3/4（子 Agent / 串行）仅在用户确认降级后执行，不经过脚本控制器；降级模式统一完成批次门禁和依赖检查，保持任务隔离、阶段记录和报告校验，文件布局尽量一致，终态记录与汇总必须遵守第 7 节同一契约，并记录降级原因、确认证据和实际执行来源，不冒称脚本控制器生成。启动控制器前的同工具模型参数检查步骤见第 5 节第 1 步。

## 2. 强制确认

在派发、镜像采集或构建前，必须：

1. 询问“是否使用批量迁移”；用户未确认时不得创建控制器或并发任务。
2. 收集每项任务的源/目标镜像、迁移方式、Dockerfile/构建上下文或采集物、验证要求与固定端口。
3. 为源镜像、`FROM` / 外部 `COPY --from` 镜像、构建阶段镜像/缓存、软件包源、测试镜像及 docker-container Builder 的 BuildKit 运行镜像建立 `dependency_acquisition_plan`。可在 `candidate-tasks.json` 的每个任务中写完整数组或 `{ "dependencies": [...] }`；任务内省略 `task_id` 时属于该任务，也可指定 `shared`。也可在预检时用 `--confirmation <路径>` 提供批次级完整计划；该计划优先，且必须包含候选任务已声明的全部依赖。仅对未提供任务级显式计划的任务自动推导缺省项：使用任务 `source`，未提供时默认 `remote`，`allowed_candidates` 可声明源镜像的许可候选。推导不能替代对构建、测试及间接依赖的完整盘点。每个任务必须恰有一个 `source_image` 项，其首个 `reference` 与任务源镜像一致；Dockerfile 每个非 `scratch`、非已有构建阶段的 `FROM` / `COPY --from` 镜像须有唯一匹配的 `base_image` 或 `build_image` 项。
4. 运行 `--preflight-only`：控制器保留显式计划、仅为需要的任务推导缺省项，计算指纹并写入 `batch-preflight-plan.json`。`source_image` 首选引用和 `buildkit_runtime` 优先检查本地缓存；BuildKit 运行镜像会先检查所有许可候选的缓存，再按顺序检查远程候选。不得假设所有依赖类型都能自动切换引用。检查任务 `eligible`、各环境证据及 `ready_for_confirmation`；按第 2.1 节补齐输入或证据并重新预检，未通过时不派发 Worker。
5. 预检通过后展示最终任务、依赖计划、选定来源、统一门禁计划、执行策略（Agent CLI / 子 Agent / 串行）及全部参数，获得用户明确确认；确认记录可继承预检计划的 `dependency_acquisition_plan` 与指纹。认证只能复用已配置的 credential helper、登录态或 CI Secret，禁止记录明文凭据。

**本地镜像计划示例**：下列数组放在 `candidate-tasks.json` 的 `task-1` 对象的 `dependency_acquisition_plan` 中，示意 Dockerfile 使用 `FROM local-base:1` 和 `COPY --from=local-tool:1`；实际任务还须列全包、工具和测试等依赖。`oci_layout` 是依赖条目的字段，不是配置 YAML 的顶层或 `preflight` 字段：

```json
[
  {"dependency": "source_image", "source": "local", "reference": "local-app:amd64"},
  {"dependency": "buildkit_runtime", "task_id": "shared", "source": "local", "reference": "local-buildkit:1"},
  {"dependency": "base_image", "source": "local", "reference": "local-base:1", "oci_layout": "/srv/oci/base"},
  {"dependency": "build_image", "source": "local", "reference": "local-tool:1", "oci_layout": "/srv/oci/tool"}
]
```

对实际使用的本地基础/构建镜像，`oci_layout` 须指向可读的绝对本地 OCI 布局目录，路径不得包含 `:`、`@` 或符号链接；`oci-layout`、`index.json` 及所需 blob 须完整且合法。控制器验证所需平台（通常 `linux/arm64`，显式构建平台则按实际平台）、描述符、大小、摘要和镜像层；布局顶层索引须恰有一个镜像描述符，引用带摘要时须与布局匹配。预检通过后执行前会复核布局及已确认的证据，并为每个使用的本地镜像在 Buildx 构建命令中编译 `--build-context <镜像引用>=oci-layout://<路径>:latest@<已验证摘要>`；缺失、无效或变化时阻塞。`buildkit_runtime`、源镜像及测试镜像仍按各自路径验证，不能用基础镜像的 `oci_layout` 代替。

对用户展示时将所有候选均为 `local` 的模式称为“仅使用本机已准备内容”：不得联网下载任何镜像、软件包或构建依赖。缺失的本地源镜像可导致 `local_closure_missing`，本地构建镜像布局不完整可导致 `LOCAL_IMAGE_CLOSURE_UNVERIFIED`；两者均须补齐并重新预检。受理模板若仍写本地镜像必然无法通过构建闭包验证，该旧表述以本节和主 Skill 为准，不得据此忽略真正的闭包错误。

若需要安装软件、变更 Docker daemon、网络或 DNS，必须逐条展示命令、影响和不执行后果，且取得对应的用户授权。

### 2.1 预检操作要求

由受理方在派发前完成统一预检并向用户展示证据；Worker 不重复预检或选择来源。启动门禁和工具准备遵守 [SKILL.md](../SKILL.md) 的「启动门禁检查」「操作准备」，字段及证据格式见 [批量配置模板](../templates/batch-migration-config.example.yaml)，本节不重复具体配置。

- **工具、DNS、连接分开判定**：检查所选 Worker Adapter、Docker CLI、daemon、Buildx、ARM64 构建能力与操作权限；Docker/Buildx 缺失记 `TOOL_MISSING`，Adapter 的可用性记录其自身探测结果，Docker 权限或 daemon 问题分别记录，不能归因为网络故障。对实际需要的远程端点分别记录 DNS（`DNS_FAILED`）和 TCP 连接（`CONNECTION_FAILED`）结果；DNS 成功不等于服务连通，TCP 可达也不等于 Registry 认证、HTTP 或镜像可用。工具安装和宿主机变更不得自动执行。
- **按实际环境分别验证**：只检查任务选定的远程依赖及显式声明的必需端点；纯本地闭包不触发公网探测，不需要的环境标为 `NOT_REQUIRED`。`host` 使用控制器的限时 DNS/TCP 检查；`image_pull`、`build`、`test` 分别以对应环境的真实操作和端点提供独立证据（`docker pull` 成功输出、实际 Builder 的 `buildx build --no-cache` 连接探测、非特权 `docker run` 探测），不能用宿主机解析成功代替容器或 Builder 连接成功。证据由执行者按 [批量配置模板](../templates/batch-migration-config.example.yaml) 的字段契约实际采集，可用 `scripts/probe_evidence.py` 一条命令生成；控制器只核验已有证据，不主动构建或运行探测容器，也无法证明外部证据未被伪造。
- **网络模式与授权**：`preflight.network_modes` 按 `build` / `test` 分别配置 `bridge`、`host` 或 `none`，缺省为 `bridge`。任务级有必需远程端点时使用该配置；某环境无实际必需远程端点时强制为 `none`。任务级 `bridge` 的构建命令为 `--network=default`，测试参数为 `--network=bridge`；`host` / `none` 分别对应 `--network=host` / `--network=none`，测试还使用 `--pull=never`。实际 Worker 必须遵循计划，控制器不能强制其执行。配置为 `none` 却需要该环境的远程依赖时阻塞。
- **host 须预先授权**：在任何 host 构建或测试探测前获得用户明确许可；预检用 `--confirmation <路径>` 传入 `host_network_authorized: true` 和与配置完整一致的 `network_modes`（包含 `build`、`test`）。授权缺失或不匹配时预检/启动阻塞。最终确认记录须保留相同模式和授权；若 BuildKit 需要 host entitlement，另行确认能力和授权。可选 `build_net_ctx` 输入须与全局构建模式匹配：bridge 接受空串或 `--network=default`，但任务实际 bridge 命令始终是 `--network=default`。
- **真实离线边界**：本地 `buildkit_runtime` 已在 daemon 缓存中时，控制器可复用且不会主动 pull；但 Buildx `docker-container` 首次构建懒启动仍可能先尝试 pull 再回退缓存。`--network=none` 仅限制构建 `RUN`，不能限制 daemon/BuildKit 的拉取、缓存、`ADD`、frontend 或启动访问。必须由用户确认并验证物理/网络隔离或实际执行路径的出口控制、本地闭包和兼容方案；不能把失败的联网尝试记为未尝试。要求无任何联网尝试时还须验证确有不触发该尝试的可行方案；无法证明或未确认时阻塞，不得假报离线成功。
- **测试与资源输入是门禁**：每项任务必须提供非空测试要求，并明确测试依赖闭包及与依赖计划一致的清单、是否需要数据及可读可遍历的数据路径、是否需要认证及已配置的安全认证方式；无依赖或无数据也须明确声明。检查输入和运行目录权限、Docker 权限、端口冲突、CPU/内存/磁盘/inode 与请求并发等资源条件。测试依赖、数据、权限、资源或必要输入未知/不足时，`ready_for_confirmation` 不通过，不得启动迁移；即使允许跳过功能测试，也不能将缺失声明当作已验证。
- **来源与敏感信息**：只使用已确认的依赖候选和安全认证机制；预检记录脱敏结果，不写密码、令牌、认证头或带凭据的 URL。确认记录中任何名称含 `proxy` 的非空字段都会被拒绝，控制器不注入代理；`proxy_config_ref` / `ca_config_ref` 不是受支持的 `build_net_ctx` 字段，也不会作为配置被控制器应用。仅在独立门禁记录保留非敏感机制标识，在实际 daemon、builder 和容器中验证部署侧代理/CA 生效，否则阻塞。来源或必要输入变更后重新预检并确认；依赖计划变化须重新计算并确认指纹，其他输入变化也不能仅凭旧指纹认定预检仍有效。

## 3. 参数契约

批量模式复用 `references/config_reference.md` 的既有参数名和单位；确认记录与 `scheduler` 使用同名字段。各参数定义位置：

- `WORKER_COUNT`、`WORKER_STALL_TIMEOUT_MIN`、`BUILD_TIMEOUT_MIN`、`MAX_RETRY`：单位、默认值与语义**复用 [config_reference.md](config_reference.md)「配置摘要」表及第 1 节「执行与并发参数」的同名条目**，本节不重复；分钟单位由控制器在比较超时时换算为秒。
- `TERMINATION_GRACE_SEC`：批量控制器专有参数，全 Skill 仅本节下表定义。

| 参数 | 单位 | 默认值 | 用途 |
| --- | --- | --- | --- |
| `TERMINATION_GRACE_SEC` | 秒 | `30` | 本地 Agent CLI 收到终止信号后的优雅退出宽限期。 |

任务文件、确认记录、示例配置和文档统一使用上述参数名与单位。

## 4. Worker 调度与输出边界

控制器只使用已配置并验证可用的 Worker Adapter（CLI 或 API）调度接口。每个 Worker 在任一时刻只运行一个短生命周期执行单元（Agent CLI 进程）；任务完成、失败、超时或取消后，执行单元必须退出。控制器校验该任务报告后，才能为下一个任务创建新的执行单元补位；不得复用旧进程，也不得由任务执行单元自行创建跨任务 CLI 进程。优先级 3/4（子 Agent / 串行）仅在用户明确确认降级后执行，不经过脚本控制器。

每个任务执行器仅可写入 `tasks/<task_id>/` 与 `<run-dir>/dockerfiles/<task_id>/`。目录约定：`<run-dir>/dockerfiles/<task_id>/` 按单镜像布局保存生成的 Dockerfile、原文件备份和决策表；`tasks/<task_id>/analysis/` 保存无 Dockerfile 场景的采集产物与分析；`tasks/<task_id>/build_reports/<task_id>.json` 保存单项目报告；`tasks/<task_id>/build_context/` 是控制器复制的原始构建上下文，同时作为批量 Docker build context；生成的 ARM64 Dockerfile 归档在 `<run-dir>/dockerfiles/<task_id>/Dockerfile.arm64`，构建前同步到 `tasks/<task_id>/build_context/Dockerfile.arm64`；镜像重构场景确需离线资源时在 `build_context/offline_resources/` 创建；`stages/`、`logs/`、`validation/` 分别保留阶段记录、Agent stdout/stderr 和构建/启动/功能验证记录及证据；`analysis/` 只用于无 Dockerfile 场景的采集分析，不与通用验证记录合并。不要创建通用 `output/` 或 `workspace/` 目录。批次状态、批次汇总和知识库串行、加锁、原子写入。

控制器生成的 `task-execution-plan.json` 必须包含任务专属 builder、`<run-dir>/dockerfiles/<task_id>/Dockerfile.arm64` 归档路径、`tasks/<task_id>/build_context/Dockerfile.arm64` 构建副本路径、`build_context/`、`analysis/`、`build_context/offline_resources/`、`build_reports/<task_id>.json` 等工件路径、已选依赖来源、构建命令和验证要求。计划中的任务级 `network_modes`、`build_command`、`validation_network_args` 及经验证的本地 OCI `--build-context` 参数须与预检证据一致。Worker 必须读取并遵守项目 Skill，但读取计划后必须直接执行控制器编译的命令，不得重新选择来源或绕过预检。

未声明固定端口的验证容器由 Docker 动态分配端口；Worker 必须记录实际端口，控制器不得提前探测或预留端口。

## 5. 启动、恢复与人工交接

1. 运行 `scripts/batch_migrate.py --prepare-intake --run-dir <run-dir>`。`--run-dir` 由 Skill 按 `arm_builds_<YYYYMMDD>` 命名后传入。控制器自动探测本机环境（CPU/内存/磁盘/Docker），生成默认配置到 `<run-dir>/config/batch-migration.yaml`（已存在时不覆盖）；如需指定其他配置可用 `--config <path>`。若当前环境与 Worker CLI 为同一 Agent 工具（如均为 OpenCode），检查并更新 `batch-migration.yaml` 中 `agent.adapters.<type>.command`（例如加上 `--model <当前模型>`），确保 Worker 复用当前可用的 LLM 模型；展示配置供用户确认/微调，然后获取任务受理 Prompt。
2. 写入 `input/candidate-tasks.json`；可在任务项提供 `source`、`allowed_candidates` 和完整 `dependency_acquisition_plan`。以 `--tasks <run-dir>/input/candidate-tasks.json --preflight-only --run-dir <run-dir>` 生成 `batch-preflight-plan.json`；如以批次确认记录提供完整计划或需授权 `host`，先根据用户实际选择准备预检用 JSON，并显式加 `--confirmation <该 JSON 路径>`。host 预检输入须已包含用户明确授权的 `network_modes` 和 `host_network_authorized: true`；这不等同于提前确认整个批次。
3. 用户确认后，按 [任务受理模板](../templates/batch-task-intake.template.txt) 第 9 步写入 `input/batch-confirmation.json`（`execution_strategy` 为受理过程决策记录，控制器不消费该键），不在此重复罗列字段；如已为 host 准备预检输入，保留一致的网络模式和授权。调度参数从已展示并确认的 `<run-dir>/config/batch-migration.yaml` 取值，其模板为 [batch-migration-config.example.yaml](../templates/batch-migration-config.example.yaml)；依赖计划与指纹可省略，由控制器继承预检计划并校验。受理模板不是可直接复制的确认 JSON，须填入本次实际确认值，不得预先写 `confirmed:true`。
4. 仅当 `confirmed=true`、`batch_enabled=true`、`preflight_plan_confirmed=true` 且确认记录与预检计划的依赖指纹一致时，才可启动控制器。控制器将确认记录、配置和预检结果固化为 `config.snapshot.json`，并将经校验的最终任务清单固化为 `input/confirmed-tasks.json`。总并发仅由 `WORKER_COUNT` 控制；资源水位只暂停/恢复新的 Worker 派发，不引入构建或验证阶段级并发参数。
5. 断点恢复必须使用同一快照中的确认参数。用户要求重试失败任务时，先展示 `manual-intervention-guide.json`、`task-final-result.json` 和日志；用户再次确认后才写入 `resume_retry_task_ids` 并以 `--resume` 启动。控制器被 Ctrl+C / SIGTERM / 异常中断时，会先终止运行中的 Worker 执行单元、再清理 cgroup 并保存状态；中断时仍在 RUNNING 的任务在 `--resume` 后重新派发新的执行单元，不会与旧进程并发写同一任务目录。

超时或失败时，控制器必须保存脱敏日志、退出码、资源采样、已有工件、诊断和人工交接项；未经确认不得清理非任务资源、变更宿主机、推送镜像或提高资源上限。

> **无可用 Adapter 的降级说明**：第 5 节的控制器启动/恢复步骤适用于已验证可用的 Adapter。所有候选均不可用时，展示实际探测证据，由用户选择补齐适配、暂停或明确确认子 Agent / 串行降级；不得强行启动控制器或静默降级。降级模式由当前环境统一完成批次门禁、依赖检查、执行计划和报告校验，记录原因与确认证据；子 Agent 每次只执行一个任务，串行时 `WORKER_COUNT=1`，任务目录尽量一致，终态与汇总须遵守第 7 节同一契约并注明实际执行方。

## 6. 启动后查询执行进度

**调用时机与责任**：批量迁移启动后可随时查询；用户询问“执行到哪了”“当前进度”“成功/失败多少任务”或“结果和日志在哪”时，当前受理 Agent 调用本脚本获取最新落盘状态后回答，不得复用旧统计。使用启动时记录的实际运行目录；路径未知时先向用户确认，不得猜测。脚本不会被控制器自动调用，也不自动定时执行。

可在另一个终端或由当前 Agent 调用只读脚本（Python 3.7+，仅依赖标准库，无需 Docker 或 Worker Adapter）：

```bash
python3 "${SKILL_DIR}/scripts/batch_progress.py" --run-dir <run-dir>
# Agent / 自动化使用结构化输出
python3 "${SKILL_DIR}/scripts/batch_progress.py" --run-dir <run-dir> --json
```

脚本扫描运行目录，一次返回总任务数、成功数、失败数、正在执行数，以及等待、重试、取消、跳过、未知状态和各任务结果/日志位置。失败数合并 `FAILED` / `BLOCKED` / `TIMEOUT`；取消和跳过单独统计，`states` 保留各原始状态计数。

- **判定依据**：优先读取控制器 `state.json`；缺失或不可读时依次回退到 `build_reports/summary.json`、任务清单及 `tasks/<task_id>/task-final-result.json`。当前状态优先于旧汇总/终态文件，避免恢复重试时重复计入旧成功或失败。Worker 的 `task-execution-status.json` 只用于展示阶段，不将其自报成功当作控制器校验通过。
- **时效性**：显示 `state_updated_at`；`RUNNING` 表示已落盘的运行状态，不保证进程仍存活，异常中断后须结合更新时间、日志核实。查询不推断成功、不触发重试、不启动 Worker，也不修改任何文件。降级模式应保持同名状态/终态文件；缺乏证据时显示 `UNKNOWN`，不猜测正在执行。
- **容错**：尚未启动、文件未生成或个别 JSON 损坏时输出可获取的信息和提示；路径越界/符号链接不读取。运行目录不存在时退出码为 `2`；有效目录查询成功返回 `0`，不以迁移失败任务数决定查询退出码。

| 内容 | 查看位置 |
| --- | --- |
| 批次汇总（尚未生成时显示约定路径） | `<run-dir>/build_reports/summary.json`、`summary.md` |
| 控制器日志 | `<run-dir>/logs/controller.log` |
| 单任务最终状态 / 迁移报告 | `<run-dir>/tasks/<task_id>/task-final-result.json`、`build_reports/<task_id>.json` |
| Worker 日志 | `<run-dir>/tasks/<task_id>/logs/agent-attempt-*.stdout.log`、`agent-attempt-*.stderr.log`（JSON 输出列出已有日志） |
| 构建、启动与功能验证记录 | `<run-dir>/tasks/<task_id>/validation/` |
| 失败后的人工交接说明 | `<run-dir>/tasks/<task_id>/manual-intervention-guide.json` |

## 7. 终态语义与汇总契约

### 7.1 不同来源及职责

| 来源 | 职责与边界 |
| --- | --- |
| Worker 单项目报告 `tasks/<task_id>/build_reports/<task_id>.json` | 记录实际执行证据，`status` 只有 `SUCCESS` / `FAILED`。控制器校验目标镜像、ARM64、构建、启动和测试等条件后才能确认成功；报告不直接决定所有控制器终态。 |
| Worker `task-execution-status.json` | 记录阶段和动态端口等运行信息，仅供进度展示及校验，不是最终成功证明。 |
| 控制器 `state.json` | 记录当前调度状态及运行句柄，用于进度和恢复，可能包含 `PENDING`、`RUNNING`、`RETRY_WAIT` 等非终态。恢复重试时它优先于旧汇总或旧终态文件。 |
| 控制器 `tasks/<task_id>/task-final-result.json` | 保存任务状态、`execution_outcome`、尝试次数、原因及交接信息的快照；最终汇总从其已确认的终态快照构造 `projects`。确认时跳过或启动失败而没有文件时，控制器先持久化再读取。 |
| 控制器 `build_reports/summary.json` / `summary.md` | 全部任务正常进入终态后，以同一份 `summary_data` 生成最终统计及可读报告；字段和格式见 [批量汇总模板](../templates/batch_migration_report_template.md)。 |
| `batch_progress.py` | 只读查询当前进度，优先 `state.json`，按第 6 节回退；非终态进度不是最终汇总，也不能以 Worker 自报成功替代控制器校验。 |

Worker 未生成报告时，控制器仍可按真实证据记录阻塞、跳过、超时或取消；不得伪造 Worker `status=FAILED` 报告，也不得从日志猜测成功。控制器报告校验失败还可能使 `execution_outcome=FAILED`（如 `REPORT_INVALID`），即使 Worker 自报 `status=SUCCESS`；两者不强制相同。单镜像若生成总览，可用 `total=1` 的同一结构；经用户确认的降级由实际执行方负责兼容的终态记录和汇总，不能假称脚本控制器生成。

### 7.2 控制器六种终态

| `state` | 含义及典型来源 |
| --- | --- |
| `SUCCESS` | Worker 成功报告通过控制器的目标镜像、架构、构建、启动、测试及端口等校验。 |
| `FAILED` | 执行或报告校验失败，且未继续重试、也未被 `block` / `skip` 策略映射为其他生命周期状态。 |
| `BLOCKED` | 任务启动准备失败，或执行失败/超时后按 `block` 策略进入阻塞，需依据证据处理。启动准备失败时可能没有 Worker 报告及原始执行结果。 |
| `TIMEOUT` | 执行总限时或无进展限时触发，且既未继续重试，也未被策略映射；无进展的 `failure_reason` 可为 `STALLED`。状态名为 `TIMEOUT`。 |
| `CANCELLED` | 执行被取消，例如触及资源硬上限；`block` / `skip` 策略不会将取消改写为阻塞或跳过。 |
| `SKIPPED` | 用户确认时跳过任务，或执行失败/超时后按 `skip` 策略结束；启动前跳过可能 `attempts=0` 且 `execution_outcome=null`。 |

`execution_outcome` 保存策略处理前控制器记录的原始执行结果，可能为 `SUCCESS`、`FAILED`、`TIMEOUT`、`CANCELLED` 或 `null`，旧记录也可能缺少该字段；它不是 Worker 报告的 `status`，也不应从最终 `state` 反推。例：`block` 可得到 `BLOCKED/FAILED`，`skip` 可得到 `SKIPPED/FAILED`；若安排重试则先进入非终态 `RETRY_WAIT`，后续尝试结果更新该字段。`test_status=waived` 是任务内功能测试被用户豁免（任务可仍为 `SUCCESS`），与任务级 `state=SKIPPED`（整个任务未执行）是不同层次；批量豁免还须获准 `allow_test_skip`、说明原因并满足其他成功校验。

特别注意 `STALLED` 的层次差异：主 Skill 对单项目报告约定 `status=FAILED`、`failure_reason=STALLED`；批量控制器检测到无进展时记录原始 `execution_outcome=TIMEOUT`、原因 `STALLED`，最终 `state` 可随重试及干预策略为 `TIMEOUT`、`BLOCKED` 或 `SKIPPED`，重试时先为 `RETRY_WAIT`。控制器终止 Worker 后可能没有单项目报告，不能因此补造 Worker `FAILED`。类似地，主 Skill 列举了 `EXCEEDED_ATTEMPTS` 作为流程性原因，但当前控制器重试耗尽后保留最后一次实际 `failure_reason`，不自动替换为该值。

### 7.3 最终聚合与中断

- 汇总以去重后的任务为单位：逐一读取合法的 `task-final-result.json`，将同一终态快照中的 `state`、`execution_outcome`、尝试次数和原因写入 `projects`，再从 `projects` 统计 `states` 和 `rollup`；单项目报告和日志不替代该事实来源。
- `rollup.success = states.SUCCESS`；`rollup.failed = states.FAILED + states.BLOCKED + states.TIMEOUT`；`rollup.cancelled = states.CANCELLED`；`rollup.skipped = states.SKIPPED`。六态 `states` 是展开明细，不再与 `rollup` 相加。
- `total = len(projects) = sum(states.values()) = sum(rollup.values())`。`merged_duplicates` 单独记录被合并任务与保留任务的映射，不进入 `projects` 或 `total`。
- JSON 的 `timestamp` 是 Unix 秒数；Markdown 页脚使用同一时间的本地 ISO 8601。JSON 与 Markdown 从同一份 `summary_data` 分别原子写出，但不构成跨文件事务。
- 仅正常完成且全部任务终态时发布最终汇总；异常或中断只保存最新 `state.json` 供恢复，不新发布本次最终汇总。中断前已有的终态文件或旧汇总可能仍在，查询时不得把旧汇总误认为当前最终结果。
