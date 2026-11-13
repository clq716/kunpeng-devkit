# 启动门禁详细规范（按需加载）

> 本文件承接 SKILL.md「启动门禁检查」的详细规范。仅在出现以下复杂情形时读取对应章节，简单场景按 SKILL.md 的快速检查清单执行：
> 离线/仅内网闭包、代理或 CA、host 网络、x86_64 远程采集、资源紧张需精细预算、`--preflight-only` 批量预检采证。
>
> 门禁总原则：按「只读盘点 → 必要准备 → 真实复检 → 用户确认」执行，记录输入、结果、证据和决策。全部必需项通过前不得派发 Worker 或开始完整迁移的采集、构建和测试（门禁所需的受控探测除外）。缺失、未知或无法验证的必需项为门禁 `blocked`，不是已执行失败；批量预检表现为 `eligible=false` / `ready_for_confirmation=false`，不得伪造 Worker 报告或控制器终态。单任务需要形成报告时按场景模板写 `status=FAILED`、对应原因和真实证据。
>
> 批量时主 Agent 先收集已确认的实际依赖并采集本文件第 3–6 节的真实证据，核对控制器能如实表达计划后再执行 `--preflight-only`；补齐或修复后重新采证、预检和确认。控制器只核验已有的非宿主环境证据，不会自动构建或运行探测容器；单任务及降级执行由实际执行方承担同样责任。

## 控制器输入能力与访问边界

`--tasks` 指定的候选任务可分别提供 `source`、源镜像的 `allowed_candidates` 或完整 `dependency_acquisition_plan`（数组或含 `dependencies` 数组的对象）；任务内依赖未写 `task_id` 时归属该任务，也可显式声明 `shared`。预检时也可通过 `--confirmation <路径>` 提供整个批次的 `dependency_acquisition_plan`；该计划优先，但必须包含候选任务中已显式声明的依赖。只有未提供显式计划的任务才从任务和 Dockerfile 推导缺省源镜像、`buildkit_runtime` 和基础镜像；`source` 使用任务声明，未声明时默认 `remote`，不保证自动发现全部 `COPY --from`、包和测试依赖。必须核对并补全实际来源、归属及许可；远程认证确认后控制器可能对所选远程镜像执行 `manifest inspect`，不得访问未授权 Registry。完整本地计划仍须通过第 5 节的 OCI 闭包和实际离线出口验证；不能手改预检结果、伪造指纹或静默联网。

## 1. 输入与配置

| 检查 | 通过条件 | 未通过时 |
| --- | --- | --- |
| 任务输入 | 场景、依赖计划和验证要求齐备 | 请求缺失信息，不推测路径、端点或凭据 |
| 配置文件 | 批量 `--prepare-intake` 生成 `<run-dir>/config/batch-migration.yaml`，用户确认/微调；不含未替换的 `<...>` | 按配置模板补齐后复检 |
| 隔离模式 | `AIRGAP_MODE=true` 时禁止公网访问；依赖可全部为 `local`，也可使用已许可且实际需要的内网源 | 本地闭包缺失或必需内网依赖未确认/不可用时阻塞；不要求为全本地方案虚配内网源 |

批量结构化配置以 [templates/batch-migration-config.example.yaml](../templates/batch-migration-config.example.yaml) 为准：按实际任务填写 `preflight.network_endpoints`、`remote_authentication`、`network_modes`、`test_requirements` 和 `probe_evidence`；需要时填写 `proposed_system_changes`。`network_modes` 仅接受 `build` / `test` 的 `host`、`bridge`、`none`，未配置的维度默认 `bridge`；控制器根据预检结果把任务实际模式编译进构建命令与测试参数。某任务的构建或测试环境没有实际必需的远程端点时，该环境强制使用 `none`；有远程依赖却配置 `none` 时阻塞。确认记录若提供 `build_net_ctx`，其输入模式须与全局配置匹配；真实执行以已确认的任务级计划为准。

## 2. Docker、架构与磁盘

检查 Docker CLI、daemon 和构建权限，生成 `DOCKER_CTX`。检查 `uname -m`、Buildx 和 binfmt/QEMU，生成 `ARCH_COMPAT`：

| 值 | 含义 |
| --- | --- |
| `full` | ARM64 原生环境 |
| `emulated` | x86_64 + Buildx + QEMU |
| `noemu` | x86_64 + Buildx，但未确认 QEMU；须执行一次最小 ARM64 探测构建验证，仅当探测构建成功后方可继续 |
| `blocked` | 当前环境不能执行 ARM64 构建 |

`ARCH_COMPAT=blocked` 时停止迁移构建与验证，建议切换到可用的 ARM64 或模拟构建机；门禁保持 `blocked`。经用户确认可仅做 Dockerfile 场景阶段 1–3 分析或镜像重构场景阶段 1–2 采集分析；若单任务因此生成报告，写 `status=FAILED`、`failure_reason=ARCH_BLOCKED`，在 `notes` 中注明已完成范围和未执行的构建、验证证据。批量未启动 Worker 时不伪造其报告。

磁盘检查必须覆盖实际 Docker daemon 和 BuildKit 的存储位置，不只看 `<run-dir>`；按第 6 节结合每任务及并发预算检查可用空间和 inode，`MIN_DISK_SPACE_GB` 只是最低参考而非全部预算。不足时阻塞并请用户处理；清理非任务资源或变更系统必须授权，处理后复检。

## 3. Registry 与镜像源

只检查依赖计划中实际需要的源镜像、基础/构建镜像、BuildKit 运行镜像和测试镜像；按 `task_id` 或 `shared` 及实际执行环境区分本地存在性与远程端点证据。不得默认访问 Docker Hub、公司 Registry 或其他未声明服务。本地镜像检查具体引用、tag/digest 和目标架构；远程镜像使用经许可的真实引用验证 manifest/拉取与权限。Registry 返回 `401` 只证明端点有响应且要求认证，**不证明镜像存在或有拉取权限**；成功访问 `/v2/` 也不等于具体镜像可用。

`301/302` 等跳转只允许访问已列为实际必需依赖且获用户许可的目标（包括认证服务、对象存储或 CDN）；不得向新主机转发凭据。Docker、包管理器或工具下载器可能自动跟随跳转，执行前须确认其访问范围并使用可验证的出口限制；无法阻止访问未许可目标时阻塞，不能先跟随再补授权。能安全获取跳转位置时，发现新目标先暂停并更新计划。具体镜像的 `manifest unknown` / `name unknown` 等经证据确认后记 `NOT_FOUND`；单一端点或路径的 `404` 不等于整个镜像或网络不存在。

## 4. 软件包源

从 Dockerfile、构建上下文、采集结果和测试要求识别实际软件包、源码及服务依赖，只探测所选远程来源及其实际使用的端点；本地包检查文件、版本、架构和可读性。备用源仅限已获许可的候选，按计划顺序验证并记录结果，不能因为配置中有默认源就访问或替换。未知新源按 SKILL.md「场景阶段执行」先暂停并更新计划。

Registry 和软件包源共用动态 `NETWORK_CTX.dependencies` 列表（见第 5 节），而非固定 Docker Hub、发行版或包管理器字段。每条记录 `task_id`/`shared`、依赖类型、脱敏引用、`source`、实际 `environment`（`host` / `image_pull` / `build` / `test`）、端点、是否必需、分层结果、时间和证据路径；同一依赖跨环境分别记录。本地项的联网状态记 `NOT_USED`，本地可用性另行记录。该列表是门禁记录，不是控制器配置字段。每次来源切换须保留原始引用、获许可候选、探测时间、脱敏结果及最终 tag/digest 或包版本；只有验证目标支持且用户许可后才改写镜像站路径。

## 5. 构建容器网络与代理

**只探测实际依赖，按环境隔离证据。** 依据第 3–4 节的来源计划，为每个已许可且实际必需的远程端点分别识别使用它的 `host`、`image_pull`、`build`、`test` 环境；对不需要的环境记 `NOT_USED`，不得用固定公网域名作通用探针。控制器自身对所选实际端点只执行限时宿主 DNS/TCP 检查，不发送 HTTP；其他环境由主 Agent 实测，不能以宿主解析或连接成功代替。

**先查工具，再查网络。** 在实际运行探测的每个环境，逐个用 `command -v <工具>` 检查将要调用的工具（如 `docker`、`curl`、`getent`、`nslookup`；Buildx 作为 Docker 插件还须 `docker buildx version`）。仅检查该方案真正要用的工具并记录结果；缺失记 `TOOL_MISSING`，不得因命令不存在或退出码 `127` 判断为 `DNS_FAILED`。本地镜像可能没有 shell 或诊断能力：先确认 shell/入口是否可用，无法执行检查时记录 `PROBE_UNSUPPORTED` 及缺失工具，不把未执行的 DNS 测试写成失败，也不额外拉取公网工具镜像。可复用已有且用户许可的本地镜像或同等诊断能力，仍须符合真实环境；无等效工具或不能证明必需端点时阻塞并请求用户提供证据。

| 结果 | 证据及边界 |
| --- | --- |
| `OK` / `REACHABLE` | 对应层实际通过；宿主 `REACHABLE` 只说明 DNS/TCP 通过，不推断 TLS、认证或对象可用 |
| `TOOL_MISSING` | 实际需要的命令或插件不存在；与 DNS/网络结果分开记录 |
| `DNS_FAILED` | 解析工具可用且对实际目标或代理主机的解析明确失败/超时；记录失败主机，不混淆代理与目标 |
| `CONNECTION_FAILED` | 已定位到 TCP 连接失败、拒绝或该阶段超时；DNS 成功不等于 TCP 成功 |
| `TLS_FAILED` | 实际 TLS 握手、证书链或主机名验证失败；禁止关闭验证来伪造通过 |
| `AUTH_REQUIRED` | 已观察到 `401`、`407` 或明确的认证/授权拒绝；不等于对象可访问 |
| `NOT_FOUND` | 具体镜像、包或资源确实不存在，并有响应或操作证据 |
| `PROBE_UNSUPPORTED` | 工具、权限或环境不足以执行所需探测；不是 DNS 失败，也不是通过 |
| `NOT_USED` | 该依赖在此环境无须联网；不代表本地依赖已验证 |

成功须分别证明所需的 DNS、TCP、TLS、认证及具体对象可用性；仅 TCP 成功或 HTTP 端点有响应不能证明其他层。服务端 `5xx`、其他 HTTP 错误或无法定位阶段的超时保留原始脱敏证据，不强行归入上述网络故障。任何失败只描述**该端点、该环境、该次操作**，不得推断整个宿主、容器或网络断网。

**按真实执行路径分别采证：**

1. `host`：仅对已选实际端点执行限时 DNS/TCP；若目标实际经代理访问，同时区分代理端点与目标，按实际协议、认证和 CA 补充验证。宿主证据不证明 daemon、BuildKit 或测试容器可达。
2. `image_pull`：检查实际 Docker daemon/远程 Docker context、登录态、代理和 Registry CA；对每个必需远程镜像保留对应实际引用的 `docker pull` 成功证据。拉取不证明构建 `RUN` 或测试网络可用，且不得访问计划外镜像或重定向。
3. `build`：使用最终任务 BuildKit builder 的驱动、节点、网络模式、代理和 CA，在实际 `RUN` 环境对每个必需构建端点做真实连接及所需协议验证；执行无缓存的 `docker buildx build --no-cache`，不能用 `docker run` 成功或普通构建成功代替。任务专属 builder 在预检后才创建时，可使用现有、默认或临时的等效 builder；必须确认并记录驱动、节点、网络、代理、CA 与最终 builder 等效，创建后复核，不等效即暂停重新采证。探测仅使用已许可并可供该 builder 使用的本地镜像/资源，不隐式拉取工具镜像；不能假定 Docker daemon 中存在的镜像已进入独立 BuildKit 节点的镜像存储，无法证明本地资源可用且不发生未许可拉取时阻塞。
4. `test`：使用实际测试容器的镜像、运行用户、网络模式、代理和 CA，对测试过程中实际访问的每个端点执行独立真实探测；测试镜像若需远程拉取，另提供 `image_pull` 证据。运行探测时使用 `--pull=never` 或经验证的等效方式，防止隐式拉取；不可用时阻塞。`docker run` 仅能证明其中真实执行的连接，不证明 BuildKit `RUN` 的连接。

**模式与授权：** 控制器按任务级预检结果编译网络参数：`bridge` 构建为 `--network=default`、测试为 `--network=bridge`；`host` 和 `none` 在对应环境分别使用 `--network=host`、`--network=none`。测试参数还包含 `--pull=never`。确认记录的可选 `build_net_ctx.build_net_arg` 在全局构建模式为 `bridge` 时接受空串或 `--network=default`，但实际编译的 bridge 构建命令始终是 `--network=default`。没有该环境的远程端点时，任务级结果强制为 `none`，须核对实际计划及独立证据；控制器不能强制 Worker 遵守命令。

选择构建或测试 `host` 前，须向用户展示隔离变化和风险并取得明确授权，复检真实执行环境中的必需端点；预检时通过 `--confirmation` 提供与 `preflight.network_modes` 完整匹配的 `network_modes`（含 `build` 和 `test`）及 `host_network_authorized: true`，最终确认记录保持一致。缺少授权或不匹配时预检/启动阻塞，不得执行 host 探测或派发。BuildKit 若需要 host 网络 entitlement，还须确认实际能力及相应授权，不得擅自开启；不能仅凭宿主或 `docker run --network=host` 成功证明构建网络。测试网络独立确认和复检，不随构建模式自动切换。

**本地闭包与离线：** 所有候选均为 `local` 时，不声明远程必需端点，不做公网探测或远程依赖下载，也不对未使用端点做 DNS/TCP/HTTP/manifest/pull；逐项验证源镜像、BuildKit 运行镜像、构建缓存/包、工具包和测试依赖在实际环境可用。对实际使用的本地 `FROM` / 外部 `COPY --from` 镜像，在唯一匹配的 `base_image` 或 `build_image` 依赖项中填写 `oci_layout` 的绝对目录路径；验证 OCI 元数据、所需平台、内容摘要及镜像层后，控制器通过 Buildx `--build-context` 绑定该引用和验证后的摘要。仅有 Docker daemon 镜像缓存不足以证明独立 builder 的本地闭包；缺少、无效或变更的布局应阻塞并重新预检。详细字段和示例见 [batch_migration.md](batch_migration.md)。

全本地构建设置 `preflight.network_modes.build=none`，测试无须联网时设置 `test=none`；`--network=none` 只约束构建 `RUN`，并不限制 daemon 或 BuildKit 的基础镜像解析、远程缓存、Dockerfile `ADD`、外部 frontend 或 builder 启动。`buildkit_runtime` 命中本地缓存时控制器不再因该运行镜像误判为缺失，也不会主动拉取；但 Buildx 的 `docker-container` 驱动在首次构建懒启动时仍可能先尝试 pull，再回退使用 daemon 缓存，不能据此宣称完全离线。执行前须与用户确认可行的真正离线方案：在经验证的物理/网络隔离环境运行，或经授权落实并验证 daemon、BuildKit、宿主和测试等实际执行路径的出口限制，同时验证本地闭包可用且关闭其他隐式远程获取；不得把被出口规则阻断的 pull 尝试记为未发生。若用户要求连联网尝试也不能发生，须另行确认与控制器兼容、经验证不触发此类尝试的方案；无法证明或未获确认时阻塞，不得假报离线成功。远程内网 SSH/SCP 仅在用户明确需要远程采集、且该主机已获许可时使用，不得将其当作公网探测或远程下载。

离线是用户预先选择的标准方案，不因离线本身添加 `WARN-OFFLINE-DEPS` 或宣称降级。若运行中临时从在线改为离线，须先暂停、获得确认、更新来源计划并重新预检；确有版本、完整性或验证覆盖风险时才按实际证据记录 warning，不得虚称已联网验证。缺少本地包/镜像时阻塞，等待用户补齐或授权新的依赖计划，不自动下载。

**代理与 CA：** 不运行会输出代理环境变量明文的 `env` / `printenv` / `set`；只在独立门禁记录中保存不含秘密的机制标识、使用范围和 CA 状态，不保存明文代理值、密码、令牌、认证头或带凭据 URL。控制器递归拒绝确认记录中名称包含 `proxy` 的非空字段（包括 `build_proxy`、`build_no_proxy` 和 `proxy_config_ref`）；执行计划不注入代理 build-arg，生成的这两个代理字段为 `null`。`proxy_config_ref` 和 `ca_config_ref` 均不是受支持的 `build_net_ctx` 字段，也不是会被控制器应用的批量配置，不能将其写入该对象或假定其生效。检查 daemon、builder、`RUN` 和测试容器各自实际生效的代理与信任链，不假定宿主配置自动传递；仅在用户确认的部署侧安全机制已真实生效并经连接复检后执行，否则阻塞。代理或 CA 变化须重新采证与确认。

**同一网络决策的三个生命周期形态**（勿混淆）：

| 概念 | 谁写入 | 阶段 | 作用 |
| --- | --- | --- | --- |
| `preflight.network_modes`（配置） | 用户/受理 Agent | 预检前 | 声明 build/test 期望模式与 host 授权 |
| `NETWORK_CTX`（门禁记录） | 主 Agent 探测 | 门禁 | 每个依赖在各环境的分层结果与证据 |
| `BUILD_NET_CTX`（计划字段） | 控制器编译 | 派发前 | 编译进任务执行计划的实际网络参数 |

`NETWORK_CTX` 为独立门禁记录；下方 `BUILD_NET_CTX` 示意控制器编译到任务计划的字段，不是新的配置模式。确认记录若填写 `build_net_ctx`，只允许 `build_net_mode`、`build_net_arg`、`build_proxy`、`build_no_proxy`、`probe_evidence`；其中代理字段必须为空。实际配置与外部证据字段以配置模板为准：

```yaml
NETWORK_CTX:
  dependencies:
    - task_id: "<task_id 或 shared>"
      dependency: "<依赖类型>"
      reference: "<无凭据的实际引用>"
      source: local | remote
      environment: host | image_pull | build | test
      endpoint: "<实际 host:port 或 null>"
      required: true
      observed_at: "<探测时间或 null>"
      layers: {}  # 按实际需要分别记录 DNS、TCP、TLS、认证和对象结果
      status: "<分层汇总结果或 NOT_USED>"
      evidence_path: "<脱敏证据绝对路径或 null>"
BUILD_NET_CTX:
  build_net_mode: bridge | host | none
  build_net_arg: "<--network=default、--network=host 或 --network=none>"
  build_proxy: null
  build_no_proxy: null
```

批量配置的 `preflight.probe_evidence` 证据条目的逐字段契约（范围/环境/端点、`operation`、`returncode`、`observed_at`、`output_path`、`PREFLIGHT_TCP_OK` 标记等）以 [批量配置模板](../templates/batch-migration-config.example.yaml) 为准，JSON 与原始输出均须脱敏。可用 `scripts/probe_evidence.py` 在指定环境执行真实探测并自动生成合规证据。只打印标记、写 JSON 或运行普通成功命令不构成证据；控制器只校验文件一致性、时间、命令和输出，不验证证据真伪、builder 等效性或最终网络，必要时由主 Agent 人工核验。

## 6. 资源、工具、测试依赖与权限预检

以下清单由主 Agent 根据已知任务和实际运行环境逐项核验、记录证据；控制器预检只覆盖自身实现的部分，不能承诺自动发现全部隐藏依赖。未知或无法证明的必需项保持阻塞，不把空值视为成功：

- **资源与并发**：按 `WORKER_COUNT` 和每任务 CPU、内存/Swap、磁盘、inode、PID 预算，加上 daemon、BuildKit、测试容器及系统余量核算并发安全上限。分别检查运行目录、构建上下文/临时目录、实际 Docker daemon 的数据根目录、BuildKit 节点或容器卷及远程构建机的文件系统；Docker context 可能指向远端，不能用本地 `<run-dir>` 空间代替。检查 cgroup/资源限制实际可用性及未受控部分，不把配置值当作已生效；不足或无法确认时调整预算并复检。
- **工具与远程采集**：分别检查主控、实际 builder、测试环境及必要的 x86 采集机上的 Docker/Buildx、目标架构能力和任务必需工具。SSH 预检仅做非交互、只读的连通性、主机身份、权限、磁盘及命令检查，不修改远端配置或安装软件；需要远程目录、SCP 或工具准备时按已确认计划另行执行，并在完成后复检。
- **输入、目录和身份**：核验 Dockerfile、所有构建上下文及其实际引用文件可读可遍历，运行、输出和临时目录可写；检查 daemon/远程 builder 对上下文、挂载和路径的实际访问方式。按宿主、容器运行 UID/GID、rootless/idmap 和挂载权限检查数据可读、测试输出位置可写；不可自动 `chmod`/`chown` 系统目录或扩大权限。
- **测试闭包与数据**：每个任务填写非空 `test_requirement` 和模板中的 `preflight.test_requirements`：`dependencies_complete`、与依赖计划一致的 `dependency_references`、`data_required`/`data_paths` 及认证状态；无依赖/数据也明确 `[]`、`false`。核对实际测试镜像、服务、工具和数据是否可用，测试数据可读、专用输出目录可写，不覆盖用户原始数据。
- **端口与安全材料**：检查已声明的固定端口/协议在目标执行机与其他任务间是否冲突；未指定固定端口时由 Docker 启动容器时动态分配并记录实际端口，不提前预留。确认运行 UID/GID、访问权限、必要 Secret 的安全引用及 CA 信任链已按执行环境配置，只记录非敏感标识和状态，不读取或记录凭据。
- **验证契约**：事先确认启动及功能测试的命令、输入、预期结果、超时和失败证据；测试依赖缺失、超时或命令未执行不能写 `pass`。可选功能测试只有经用户明确允许、记录原因和剩余风险才记 `test_status=waived`（成功条件见主 Skill「报告生成与知识沉淀」），不得把跳过写成验证成功；启动验证仍须符合报告成功条件。

来源、builder/网络/代理/CA、测试数据和资源预算等变更后，重新验证受影响项；计划或依赖发生变化还须重新计算预检指纹并取得用户确认。
