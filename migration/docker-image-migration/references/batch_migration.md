# 批量镜像迁移

## 1. 适用范围与流程

仅在用户提供多个镜像、要求并行处理，或明确要求批量迁移时使用本流程；未明确确认批量模式时，仍执行主 Skill 的单镜像流程。

> **任务受理** → **执行策略选择** → **统一前置门禁与用户确认** → **受控 Worker 调度** → **单任务执行计划** → **报告校验与批次汇总**
- **控制器**：由 `scripts/batch_migrate.py` 实现，负责安全预检、编译单任务执行计划、创建/监控/回收 Worker 执行单元，以及串行汇总结果。控制器是进程管理器，不是独立 Agent。
- **Worker**：只执行控制器下发的一个 `task-execution-plan.json`，不得重复受理、预检或来源选择。Worker 执行单元可以是 Agent CLI 进程（如 opencode）。

### 1.1 执行策略选择

在派发任务前，**必须** 按 SKILL.md「执行策略选择」章节的优先级确定 Worker 执行方式。脚本控制器仅在确认本机有可用 CLI 时被调用：

1. **用户指定 CLI**：用户在确认时明确指定了 Agent CLI 路径或类型 → 使用或安装后使用 → 调用脚本控制器
2. **探测本机 CLI**：用户未指定，按配置中声明的 `agent.adapters` 候选探测可用的 Agent 执行入口（如 opencode、devkitai 或客户自有 Adapter）→ 使用首个可用的 → 调用脚本控制器
3. **使用子 Agent**：本机无可用 CLI，但当前环境支持子 Agent 调度 → 通过子 Agent 接口派发 Worker，全权控制整体流程，生成的文件保持与控制器脚本执行生成的文件结构一致；**不调用脚本控制器**
4. **串行执行**：既无 CLI 也无子 Agent → 当前会话顺序执行，`WORKER_COUNT` 强制为 1；**不调用脚本控制器**

> 优先级的强制约束（禁止假设 CLI 不存在、禁止自行降级、禁止绕过批量控制器）见 SKILL.md「执行策略选择」章节。优先级 3/4 直接执行，不经过脚本控制器，生成的文件结构尽量与脚本控制器执行时一致。
> **同工具 LLM 模型对齐**：当当前环境与 Worker CLI 为同一 Agent 工具（如均为 OpenCode）时，必须在启动控制器前检查并将 `<run-dir>/config/batch-migration.yaml` 中 `agent.adapters.<type>.command` 的模型参数（如 `--model <当前模型>`）或 CLI 配置修改为与当前会话一致的可用 LLM 模型，防止 Worker 进程落入无密钥的默认模型；不同工具时提示用户确认 Worker 工具自身的模型与密钥配置，若检查到 Worker 默认配置的 LLM 可用则无需向用户确认。

## 2. 强制确认

在派发、镜像采集或构建前，必须：

1. 询问“是否使用批量迁移”；用户未确认时不得创建控制器或并发任务。
2. 收集每项任务的源/目标镜像、迁移方式、Dockerfile/构建上下文或采集物、验证要求与固定端口。
3. 为源镜像、FROM 基础镜像、构建阶段镜像/缓存、软件包源、测试镜像和 docker-container Builder 的 BuildKit 运行镜像建立 `dependency_acquisition_plan`（控制器根据 `candidate-tasks.json` 与 `Dockerfile` 自动推导生成；如需为某任务指定 `source:"local"` 或多候选回退 `allowed_candidates`，可直接作为可选字段写在 `candidate-tasks.json` 的任务项中）。每项必须标记所属 `task_id` 或共享范围 `task_id:"shared"`；每个任务必须恰有一个 `source_image` 项且其首个 reference 与任务源镜像一致；本地闭包模式下 Dockerfile 每个非 `scratch` 的 `FROM` 必须有唯一的 `base_image` 项。对用户展示时将所有候选均为 local 的模式称为“仅使用本机已准备内容”：不允许联网下载任何镜像、软件包或构建依赖。每项远程依赖可声明多个已许可候选来源，并按声明顺序预检；仅声明 local 候选且本地缺失时，以 `local_closure_missing` 阻止批次。
4. 运行 `--preflight-only`：控制器直接从 `candidate-tasks.json` 自动推导依赖计划并计算指纹写入 `batch-preflight-plan.json`。
5. 展示最终任务、依赖计划、选定来源、统一门禁计划、执行策略（Agent CLI / 子 Agent / 串行）及全部参数后，获得用户明确确认；确认记录自动从预检计划继承 `dependency_acquisition_plan` 与指纹。认证只能复用已配置的 credential helper、登录态或 CI Secret，禁止记录明文凭据。

若需要安装软件、变更 Docker daemon、网络或 DNS，必须逐条展示命令、影响和不执行后果，且取得对应的用户授权。

## 3. 参数契约

批量模式复用 `references/config_reference.md` 的既有参数名和单位；确认记录与 `scheduler` 使用同名字段。

| 参数 | 单位 | 默认值 | 用途 |
| --- | --- | --- | --- |
| `WORKER_COUNT` | 个 | `3`（资源计算失败时的默认值） | 用户确认的并发执行单元数。默认范围 2-8。默认由统一前置门禁基于实际资源计算，计算失败时默认为 3； |
| `WORKER_STALL_TIMEOUT_MIN` | 分钟 | `20` | 单任务无进展限时。仅当日志、阶段记录、任务状态、BuildKit 状态和任务容器状态均未变化时触发 `STALLED`。 |
| `BUILD_TIMEOUT_MIN` | 分钟 | `60` | 单任务总执行限时。即使持续有进展，达到该限时仍受控终止并交接。 |
| `MAX_RETRY` | 次 | `3` | 单任务最大重试次数；超过后标记 `EXCEEDED_ATTEMPTS`。 |
| `TERMINATION_GRACE_SEC` | 秒 | `30` | 本地 Agent CLI 收到终止信号后的优雅退出宽限期。 |

控制器内部仅在比较超时时将分钟换算为秒；任务文件、确认记录、示例配置和文档统一使用上述参数名与单位。
## 4. Worker 调度与输出边界

控制器只使用本机已验证的 Agent CLI 调度接口。每个 Worker 在任一时刻只运行一个短生命周期执行单元（Agent CLI 进程）；任务完成、失败、超时或取消后，执行单元必须退出。控制器校验该任务报告后，才能为下一个任务创建新的执行单元补位；不得复用旧进程，也不得由任务执行单元自行创建跨任务 CLI 进程。优先级 3/4（子 Agent / 串行）直接执行，不经过脚本控制器。

每个任务执行器仅可写入 `tasks/<task_id>/` 与 `<run-dir>/dockerfiles/<task_id>/`。目录约定：`<run-dir>/dockerfiles/<task_id>/` 按单镜像布局保存生成的 Dockerfile、原文件备份和决策表；`tasks/<task_id>/analysis/` 保存无 Dockerfile 场景的采集产物与分析；`tasks/<task_id>/build_reports/<task_id>.json` 保存单项目报告；`tasks/<task_id>/build_context/` 是控制器复制的原始构建上下文，同时作为批量 Docker build context；生成的 ARM64 Dockerfile 归档在 `<run-dir>/dockerfiles/<task_id>/Dockerfile.arm64`，构建前同步到 `tasks/<task_id>/build_context/Dockerfile.arm64`；镜像重构场景确需离线资源时在 `build_context/offline_resources/` 创建；`stages/`、`logs/`、`validation/` 分别保留阶段记录、Agent stdout/stderr 和构建/启动/功能验证记录及证据；`analysis/` 只用于无 Dockerfile 场景的采集分析，不与通用验证记录合并。不要创建通用 `output/` 或 `workspace/` 目录。批次状态、批次汇总和知识库串行、加锁、原子写入。

控制器生成的 `task-execution-plan.json` 必须包含任务专属 builder、`<run-dir>/dockerfiles/<task_id>/Dockerfile.arm64` 归档路径、`tasks/<task_id>/build_context/Dockerfile.arm64` 构建副本路径、`build_context/`、`analysis/`、`build_context/offline_resources/`、`build_reports/<task_id>.json` 等工件路径、已选依赖来源、构建命令和验证要求。Worker 必须读取并遵守项目 Skill，但读取计划后必须直接执行控制器编译的命令，不得重新选择来源或绕过预检。

未声明固定端口的验证容器由 Docker 动态分配端口；Worker 必须记录实际端口，控制器不得提前探测或预留端口。

## 5. 启动、恢复与人工交接

1. 运行 `scripts/batch_migrate.py --prepare-intake --run-dir <run-dir>`。`--run-dir` 由 Skill 按 `arm_builds_<YYYYMMDD>` 命名后传入。控制器自动探测本机环境（CPU/内存/磁盘/Docker），生成默认配置到 `<run-dir>/config/batch-migration.yaml`（已存在时不覆盖）；如需指定其他配置可用 `--config <path>`。若当前环境与 Worker CLI 为同一 Agent 工具（如均为 OpenCode），检查并更新 `batch-migration.yaml` 中 `agent.adapters.<type>.command`（例如加上 `--model <当前模型>`），确保 Worker 复用当前可用的 LLM 模型；展示配置供用户确认/微调，然后获取任务受理 Prompt。
2. 写入 `input/candidate-tasks.json`（可在任务项内直接附带可选字段 `source` 和 `allowed_candidates`），再以 `--tasks <run-dir>/input/candidate-tasks.json --preflight-only --run-dir <run-dir>` 生成统一门禁计划 `batch-preflight-plan.json`。
3. 用户确认后，写入 `input/batch-confirmation.json`。确认记录至少包含 `confirmed`、`confirmed_at`、`batch_enabled`、`preflight_plan_confirmed`、`task_source`、`WORKER_COUNT`、`BUILD_TIMEOUT_MIN`、`WORKER_STALL_TIMEOUT_MIN`、`MAX_RETRY`、`intervention_policy`、`agent_preference` 与 `execution_strategy`（`dependency_acquisition_plan` 与 `dependency_plan_fingerprint` 可省略，由控制器自动继承预检计划并校验）。
4. 仅当 `confirmed=true`、`batch_enabled=true`、`preflight_plan_confirmed=true` 且确认记录与预检计划的依赖指纹一致时，才可启动控制器。控制器将确认记录、配置和预检结果固化为 `config.snapshot.json`，并将经校验的最终任务清单固化为 `input/confirmed-tasks.json`。总并发仅由 `WORKER_COUNT` 控制；资源水位只暂停/恢复新的 Worker 派发，不引入构建或验证阶段级并发参数。
5. 断点恢复必须使用同一快照中的确认参数。用户要求重试失败任务时，先展示 `manual-intervention-guide.json`、`task-final-result.json` 和日志；用户再次确认后才写入 `resume_retry_task_ids` 并以 `--resume` 启动。

超时或失败时，控制器必须保存脱敏日志、退出码、资源采样、已有工件、诊断和人工交接项；未经确认不得清理非任务资源、变更宿主机、推送镜像或提高资源上限。

> **无 CLI 降级说明**：当探测无可用 Agent CLI 时，不调用脚本控制器，直接决定是否降级为子 Agent 或串行执行。子 Agent 模式通过子 Agent 接口为每个任务创建独立子 Agent；串行模式在当前会话顺序执行每个任务（`WORKER_COUNT` 强制为 1）。尽量使生成的文件结构与脚本控制器执行时一致。阶段顺序、记录格式、输出隔离和报告校验规则与 CLI 模式完全一致。
