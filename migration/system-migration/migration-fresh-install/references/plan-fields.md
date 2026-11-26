# 阶段 3 计划、确认与预检

本文件供编写和校验计划字段时查阅。计划编制、诊断和授权见 `references/planning.md` 的“编写规格并生成计划”至“审阅与授权”。

- [运行环境与凭据](#运行环境与凭据)
- [顶层与组件](#顶层与组件)
- [范围契约](#范围契约)
- [变量](#变量)
- [操作字段](#操作字段)
- [验收字段](#验收字段)
- [可选控制项](#可选控制项)

## 运行环境与凭据

在鲲鹏 Linux 环境使用 Python 3.7.9 或更高版本及 Bash。文档提取、下载和构建工具按实际输入和任务计划准备。

| 设置 | 规则 |
| --- | --- |
| 环境变量 | 预检、步骤和验收继承 `component.env`。步骤可覆盖同名变量。按实际工具和服务账户设置 `PATH`、`JAVA_HOME`、动态库路径及文件权限。 |
| 工作目录 | 组件、步骤和验收的 `cwd` 使用 `$TASK_ROOT/work/` 或其子目录的绝对路径。执行器的 `HOME`、临时目录和构建缓存也留在工作区。 |
| 服务环境 | 运行目录、账户和环境按实际部署配置。 |

通过环境变量或 `--env-file` 提供凭据。环境文件放在任务内，权限为 `0600`，每行使用字面量 `KEY=VALUE`。含凭据引用的配置按服务需要设为 `0600` 或 `0640`，将读取权限限于所需账户或组。

规格、分析摘要、用户决定记录和交付保留变量引用、凭据用途和原回复引用。调用、探测与交付避免回显真实口令、API Key 或带凭据的 URL。执行器在日志、进度和交付中对识别到的环境值脱敏。

## 顶层与组件

| 字段 | 要求 |
| --- | --- |
| `schema_version`、`scenario` | 正式计划为 `"1.0"` 和 `"FRESH_INSTALL"`，可由 `plan` 补齐。 |
| `plan_id` | `init` 返回的 `task_id`，恢复时沿用。 |
| `analysis_confirmation_id` | `plan` 自动关联本任务当前的输入分析确认。 |
| `created_at` | `plan` 生成的时间。 |
| `target` | 鲲鹏 Linux。`os` 为 `"linux"`，`arch` 取系统架构标识 `"aarch64"` 或 `"arm64"`，`workspace` 为任务目录下的 `work/` 绝对路径。 |
| `inputs` | 每项填写 `id` 和实际绝对路径，路径位于本任务的 `inputs/`。 |
| `components` | 非空组件数组，按 `depends_on` 排序。 |
| `deployment_contract` | 材料、目标、用户决定和验收范围。 |

每个组件填写唯一的 `id`、`kind`、非空的 `steps` 和 `verify`。`kind` 可取 `java`、`frontend`、`middleware` 或 `database`。`depends_on` 引用真实组件，依赖关系须无环。步骤和验收的 `id` 在本组件内唯一。

组件 `name` 说明实际对象。声明 `version` 时绑定同一完整版本的版本检查。产品专属步骤和验收见 `references/planning.md` 的“组件准备与适配”。

## 范围契约

| 字段 | 要求 |
| --- | --- |
| `goal` | 用户本次目标。 |
| `materials` | `input_id` 和 `role`，覆盖全部 `inputs`。无本地材料时可空。 |
| `facts` | 非空，每项包含 `name`、`value`、`source`。 |
| `assumptions` | 影响结果的推断或默认值，可空。 |
| `routes` | 逐组件记录用户已选定的国产化路线。 |
| `versions` | `component_id`、`check_id`、`expected`、`source`，关联精确的 `version` 检查。 |
| `outcomes` | 唯一 `id`、`description` 和实际 `checks` 引用。 |
| `deviations` | 稳定 `id`、具体偏离及已取得的决定，可空。 |
| `access` | 在线组件的实际访问方式和 `check_ref`。 |
| `pending_questions` | 未解决的必要问题。清空后才能确认执行范围。 |

路线包含 `component_id`、`reference_technology`、`target_technology`、`mode`、`basis` 以及已确认的 `target_version`。每个组件的路线沿用确认结果。指定版本时通过 `versions` 关联精确的版本探测。

`mode` 为 `install`、`retain` 或 `replace`。替换时填写 `adaptation.strategy`，用 `step_refs` 指向实际改造步骤，用 `check_refs` 指向兼容性及业务检查。引用格式为 `组件ID/步骤或检查ID`，可引用受影响的其他组件。

### 数据库兼容模式

`adaptation.database_compatibility` 为可选的结果说明。目标支持对应源库模式时设置，不支持时跳过。源数据库沿用路线的 `reference_technology`，具体参数见 `references/planning.md` 的“数据库兼容模式”及产品小节。

| 字段 | 要求 |
| --- | --- |
| `supported` | 布尔值，表示目标是否支持相应模式。可用 `{"supported": false}` 记录跳过结果。 |
| `basis` | 可选的目标版本资料或能力查询依据。 |
| `mode`、`scope`、`object` | 可记录实际采用的模式、作用层级和业务库或实例。 |
| `step_refs` | 可关联常规计划中的模式配置及回查步骤。 |
| `check_refs` | 可关联实际生效值查询，按所选模式设置输出断言。 |
| `reason` | 可说明目标未支持对应源库模式的情况。 |

设置兼容模式时，将相应操作纳入常规计划；不支持时省略相关配置和验收。业务继续按实际 SQL 适配结果验收。

版本替代时，在 `versions` 保留 `requested` 和 `expected`，用 `deviation_id` 关联偏离记录。`checks` 引用使用 `component_id/check_id`。

| 验收状态 | 填写规则 |
| --- | --- |
| `REQUIRED` | 默认状态，关联至少一个实际检查。 |
| `DEFERRED` | 用户明确暂缓。填写 `reason` 和 `decision_ref`，保留待验收项，`checks` 可空。 |
| `PENDING_MANUAL` | 需人工完成浏览器操作等验收。写明待查证事项，保留待验收项，`checks` 可空。 |

`access` 包含 `component_id`、`name`、`kind`（`page`、`api`、`health`）、`url`、`method` 和 `check_ref`。页面及非回环地址默认 `scope=client`，回环 API 和健康入口默认 `scope=target`。可用 `authentication` 描述访问所需的认证方式或凭据引用。客户端入口的 `network` 描述与检查见 `references/deployment-and-verification.md` 的“浏览器与客户端访问”。

`operational_conditions` 为可选的运行限制数组。每项包含 `id`、`description`、`decision_ref`，有效期可用 `expires_on` 记录，格式为 `YYYY-MM-DD`。

## 变量

| 语法 | 含义 |
| --- | --- |
| `${work}` | 本任务的 `work/`。 |
| `${component}` | 本任务 work 下的组件工作目录 |
| `${input.ID}` | 对应输入的绝对路径 |
| `${env.NAME}` | 显式环境变量，缺失时预检失败 |
| `$${NAME}` | 输出字面量`${NAME}`用于Shell/配置 |

变量按字面值替换。组件目录按 `kind` 归入 `$TASK_ROOT/work/`。构建 `artifact` 填写相对于 `source` 的确定产物路径，运行时解析为绝对路径并检查边界。填写实际产物名。

部署步骤、安装参数和验收命令使用组件的实际安装绝对路径。组件工作目录可用于暂存输入、构建和安装准备。

复杂 Shell、POM 和配置内容先写成任务内的独立文件，再用 `copy` 纳入计划，或按实际绝对路径执行脚本。内嵌内容中，由 Shell 或构建工具解释的变量使用转义写法，例如 `$${COMMIT}`、`$${project.basedir}`、`$${LD_LIBRARY_PATH}`。变量替换用于执行与验收字段。材料事实及范围说明保留原文中的变量示例。

## 操作字段

| `type` | 核心字段 |
| --- | --- |
| `command` | 非空字符串数组 `argv`，可写入明确的 Shell 命令。 |
| `copy` | `source`、`destination`。 |
| `write` | `path`、`content`。 |
| `patch` | `path`、`old`、`new`。`old` 必须匹配实际内容。 |
| `download` | 稳定的 `artifact_id`、`destination`，以及 `urls` 或 `manual_file`。 |
| `package_install` | 稳定的 `artifact_id`、`manager`、`packages`。 |
| `devkit_install` | 明确的 `devkit_config`。可用 `local_archive`、`local_directory` 或 `manual_file`。 |
| `pkg_mig` | `package` 和实际顶层启动器路径 `devkit`。可用 `notice_checks` 关联处理扫描通知的业务验收，格式为 `组件ID/检查ID`。 |
| `java_build` | `source`、`tool`（`maven` 或 `gradle`）、`artifact`、`output`。 |
| `java_repack` | `package`、`source`、`output`，以及要重编译的 `sources` 或要更新的 `resources`、`libraries`。 |
| `frontend_build` | `source`、`artifact`、`output`。按项目填写 `package_manager`。 |

通用可选项包括 `cwd`、`env`、`timeout`、`requires_commands`、`provides_commands`、`required_files`、`provides_files`、`required_dirs` 和 `provides_dirs`。组件环境由步骤和验收继承，可按步骤覆盖。

### 文件与目录产出

`provides_files` 声明本步骤成功结束时实际存在的文件。变量解析后，每一项都必须是确定的绝对文件路径。预检可延后已知生产者的文件检查。执行时，即使命令返回成功，任何已声明文件缺失也会触发 `STEP_OUTPUT_MISSING`。

实际输出为目录时使用 `provides_dirs`。后续依赖目录的步骤或验收使用 `required_dirs`。两者填写绝对路径或可解析为绝对路径的变量。目录产出只证明目录存在。依赖目录内具体文件时，同时声明该文件的生产和消费关系。

执行器在恢复和最终交付前复核成功步骤声明的保留产物。对按计划会被删除或移走的中间产物，在 `transient_outputs` 列出其在 `provides_files` 或 `provides_dirs` 中的同一项。这些产物仍需在生产步骤结束时存在。

禁止将安装器自动生成的时间戳日志、随机命名日志、通配符或假定存在的固定日志名直接写入 `provides_files`。原始日志按实际文件名保留为过程证据。下游需要稳定文件时，在计划中预先选择一种方式。

- 安装命令成功后，将本次调用实际生成的日志复制到工作区内的稳定路径。由执行复制的步骤声明该文件。
- 在安装命令所在步骤内生成稳定的成功标记，例如 `${component}/install.ok`。步骤开始时移除该步骤的旧标记，安装命令返回成功后再写入。将标记写入该步骤的 `provides_files`，下游按需通过 `required_files` 引用。运行状态和业务结果继续由验收步骤检查。

先确认归档内部实际名称、安装器输出及选定的执行分支，再声明产物。条件分支只声明当前路线必然生成的文件。目录、库的版本软链接和安装器实际生成的文件名应逐项核对。验收的 `after_steps` 指向现有生产者 ID，修订计划后同步核对引用。

### 工具依赖与执行参数

用 `requires_commands` 声明启动步骤前就要可用的外部命令。预检及执行均检查显式依赖。Shell 在同一步中先生成或安装再调用的工具，用 `provides_commands` 声明其实际名称或路径。预检可延后检查该 Shell 内推断出的调用。

| 可选项 | 默认或约束 |
| --- | --- |
| 命令和构建的 `timeout` | 默认 1800 秒。 |
| 下载的 `connect_timeout`、`timeout` | 默认分别为 10 秒、120 秒。`urls` 最多 3 项。 |
| 下载和系统包安装的 `max_attempts` | 1 至 3，默认 3，跨恢复累计。 |
| 下载的 `ca_bundle` | 本任务内导入的 CA 文件。 |
| `pkg_mig` 的 `timeout_minutes` | 正整数，默认 60 分钟。 |
| `patch` 的 `count` | 正整数，默认 1。 |
| `write`、`patch` 的 `mode` | 八进制字符串。新文件默认 `0644`，既有文件保留原权限。 |
| 构建的 `args` | 非空时替代默认参数，仍遵守完整构建范围。 |
| `build_override_approval` | 构建范围变化时的真实用户决定。 |

`java_build` 的 Maven 默认参数为 `-B package`，Gradle 为 `--no-daemon build`。前置步骤负责准备源码时，请声明产出目录或 Wrapper 路径，执行器在构建前确认 `mvnw`、`gradlew` 或系统构建工具可用。前端构建默认参数为 `run build`。源码尚未复制到位时，声明 `package_manager` 供预检，执行时再核对实际项目清单和锁文件。

`java_repack` 的参数示例和适用范围见 `references/planning.md` 的“JAR/WAR 改造”。

## 验收字段

| `type` | 核心条件 |
| --- | --- |
| `command` | `argv`，`exit_code` 默认 `0`，可设 `stdout_contains` 或 `stdout_regex`。 |
| `version` | `argv`、`expected`、`version_regex`。用捕获组 1 提取完整版本。 |
| `http` | `url`，`method` 默认 `GET`，`status_code` 默认 `200`。 |
| `tcp` | `host`、`port`。 |
| `file` | `path`，可设 `min_bytes` 或 `contains`。 |

HTTP 按实际响应选择 `response_kind`。异常输入等用例显式填写约定的 `status_code`，并检查对应错误响应。

| `response_kind` | 必需断言 |
| --- | --- |
| `text` | `body_contains` 或 `body_regex`。 |
| `json` | 非空的 `json_assertions`。 |
| `image` | `content_type` 和正数 `min_bytes`。 |
| `binary` | `content_type`、正数 `min_bytes` 和 `body_magic_hex`。 |

`json_assertions` 使用键或数组索引组成的 `path`，并配合 `equals` 或 `nonempty`。`equals` 比较类型和值，`nonempty` 适用于字符串、数组或对象。

HTTP 可设 `headers`、`request_body`、`allow_redirects`（默认 `true`）、`max_redirects`（默认 5，可取 0 至 10）、`expected_final_url` 和 `max_bytes`（默认 1 MiB）。证据仅记录响应断言及元数据。

验收默认 `attempts=10`、`interval=1` 秒、`timeout=10` 秒。`total_timeout` 默认按 `attempts × (timeout + interval)` 计算，可显式缩短。`after_steps` 使用 `component_id/step_id` 引用版本探测依赖的生产步骤。`requires_commands`、`required_files` 和 `required_dirs` 列明实际依赖。

HTTP 和版本验收默认 `retry_on: "unavailable"`。HTTP 仅在请求暂时无法完成或返回可重试状态时等待。收到期望状态但断言不匹配，或版本命令已经返回失败或不匹配结果时，立即留下证据。确有状态渐进变化的业务检查可显式设置 `retry_on: "any_failure"`，并列明尝试次数和总时限。

## 可选控制项

| 位置/字段 | 用途 |
| --- | --- |
| `target.min_free_mb` | 默认 256，执行前检查可用空间。 |
| `component.requires_root` | 需要系统权限时声明。 |
| `component.required_free_ports` | 需要空闲的 TCP 端口（1 至 65535）。恢复时，只有确认端口由本任务启动的进程监听，才可将占用标为 `DEFERRED`。 |
| `step.port_bindings` | 启动步骤的端口归属证据，每项包含 `port` 和 `pid_file`。端口须在组件的 `required_free_ports` 中，PID 文件须是本步骤在工作区内的 `provides_files`，内容为实际监听进程的 PID。 |
| `component.provides_commands` | 供后续组件使用的明确命令。 |
| `pending_decisions` | 尚未解决的业务冲突，非空时阻塞。 |
| `system_changes` | 系统集成文件的精确 `path` 和 `reason`。 |
| `external_install_roots` | 组件部署目录的 `component_id`、绝对 `path` 和 `reason`。已有单独用户决定时可附 `decision_ref`。 |

按用户指定或组件惯例选取组件的程序、部署配置、持久化数据及运行资源路径。用 `external_install_roots` 记录工作区外的具体组件目录，使用真实绝对路径，并与任务根和本包目录分开。应用发布到中间件的子目录时，为应用单独声明实际发布目录。计划审阅时展示实际位置及选取依据。服务单元等精确的系统集成文件用 `system_changes` 声明。

下载、解包及构建输出留在 `$TASK_ROOT/work/`。发布时用 `purpose: "deployment"` 标记写入上述组件目录的 `copy`、`write` 或 `patch`，相应 `file` 验收也使用这一用途。安装器由 `command` 调用时，在参数或响应文件中写明实际部署目标，命令仍从工作区启动。发布、安装器或 `package_install` 需要声明工作区外的部署文件或目录时，设置 `purpose: "deployment"` 并分别使用 `provides_files` 或 `provides_dirs`。已有系统程序通过 `requires_commands` 引用其实际路径。

例如，可在计划中为组件 `app` 声明 `/srv/example-app` 为程序目录、`/var/lib/example-app` 为运行数据目录，先构建 `${component}/dist/app.jar`，再用以下步骤发布制品。实际路径、权限、数据初始化及服务管理按组件需求列入计划。

```json
{
  "id": "publish",
  "type": "copy",
  "purpose": "deployment",
  "source": "${component}/dist/app.jar",
  "destination": "/srv/example-app/app.jar",
  "provides_files": ["/srv/example-app/app.jar"]
}
```
