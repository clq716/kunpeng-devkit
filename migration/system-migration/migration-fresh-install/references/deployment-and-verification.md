# 阶段 4 执行与组件验收

- [执行计划](#执行计划)
- [介质获取与补件](#1-介质获取与补件)
- [系统包与构建](#2-系统包与构建)
- [工具配置与安装](#3-工具配置与安装)
- [最终 Java 制品扫描](#4-最终-java-制品扫描)
- [运行进度](#5-运行进度)
- [组件验收](#6-组件验收)
- [浏览器与客户端访问](#7-浏览器与客户端访问)

## 执行计划

取得执行授权后，从任务的 `work/` 目录启动。将 `FRESH_INSTALL_CLI` 和 `PLAN_FILE` 分别设为 `scripts/fresh_install.py` 与正式计划的实际绝对路径。按 `references/plan-fields.md` 的“运行环境与凭据”准备执行环境。使用凭据文件时，附加 `--env-file` 并指定任务内文件的绝对路径。

```bash
python3 "$FRESH_INSTALL_CLI" execute --plan "$PLAN_FILE" --yes --summary
```

## 1. 介质获取与补件

编写计划前核对本地介质、系统软件源或 URL 对应的实际文件、完整版本、架构及目标 OS。镜像索引和门户可用于定位介质，计划中使用具体包地址。

`download` 步骤填写稳定的 `artifact_id`、`destination`，以及 `urls` 或 `manual_file`。每个制品的所有镜像合计最多尝试三次。计数在发起请求前写入 `$TASK_ROOT/work/state/download-state.json`。

连接和传输总时长均有限制。`curl` 内部重试为 0，连续 30 秒平均速度低于 1 字节/秒时结束本次传输。每轮从计划的首选源开始，再轮换其余源。`DOWNLOAD_SOURCE_SELECTED` 记录实际主机、来源顺序和累计次数。更换 URL、修改步骤名、中断或恢复时沿用累计次数。用完三次后返回 `WAITING_USER`，停止依赖该制品的操作。

先根据目标侧的实测吞吐或已知可用镜像排序来源。单次时限按制品字节数、实测字节每秒和必要余量设置。到达时限但已经收到部分数据时，同一轮、同一直接来源在强 `ETag` 和有效范围响应支持下续传。切换来源独立开始，范围不符时舍弃不完整数据。下载日志及预算的 `last_transfer` 记录已收字节、复用字节和本次耗时。源地址变更或补件继续使用原制品 ID。

需要源码时使用版本或提交对应的归档，统一通过计划获取。归档准备步骤以完整解包成功和约定产物为准。使用已有本地包时先导入任务再引用。

本轮遇到返回 HTTP 401、403、404、410 或返回 HTML 错误页的源时跳过该源，尝试已列入计划的其他源。已列来源均被判定为失效时提前返回 `DOWNLOAD_SOURCE_INVALID`，等待确认正确地址、访问权限或提供本地包。保留已用次数。

交给用户处理时，列出制品、版本、来源、次数、最后错误和日志位置，请其修复网络或提供本地包。将补充的包导入 `$TASK_ROOT/inputs/`，在失败步骤填写 `manual_file` 后恢复，从该本地包继续。

TLS 证书错误立即交给用户处理，保持证书验证开启。可使用导入的 `ca_bundle`、修复系统信任链或补充本地包。已用次数保留。

下载只检查文件非空、明显错误页和声明的包格式，不做额外完整性或安全扫描。

## 2. 系统包与构建

系统依赖使用 `package_install`，明确 `manager`、`packages` 和稳定的包组 `artifact_id`。同一包组跨恢复最多调用三次，每次失败即停止并诊断。通过该计划动作统一记录次数。

按目标环境选择包管理器和具体软件包。执行器从任务工作区调用管理器并保存日志。系统包及其登记状态沿用发行版的目录布局。三次预算按执行器调用计数。将软件源、所需权限及安装涉及的系统变更写入计划。

`java_build` 同一步跨恢复最多三次。前端依赖安装按组件共用三次预算。依赖已安装、声明与锁配置未变且 `node_modules` 存在时复用。源码修复后重新编译，依赖变化使用剩余安装预算。

## 3. 工具配置与安装

`assets/tools.json` 的每个工具条目包含 `toolname`、`version` 和 `download_urls`。`toolname` 对应制品名的前缀，执行器按工具名和版本推导包名。

```bash
python3 "$FRESH_INSTALL_CLI" tool-config
python3 "$FRESH_INSTALL_CLI" tool-config --tool devkit
python3 "$FRESH_INSTALL_CLI" tool-config --tool vineflower
```

计划或命令显式给定的本地工具路径优先。自动获取时，在 Skill 根目录同级的 `toos/` 及其子目录查找同名、同版本的手工上传包。找到后复制到 `$TASK_ROOT/work/packages/`，检查包格式并记录 `TOOL_PACKAGE_REUSED`。恢复工具安装时可复用本任务下载成功且仍有效的归档。需要传输时沿用原预算，下载产物保存在任务目录。

**DevKit**

计划含 `devkit_install` 时，`plan` 将版本、下载地址及推导的包名、解包目录、启动器冻结到 `devkit_config`。复用时在 `toos/` 查找该版本的 `DevKit-AI-Migration-Tool-<version>-Linux-Kunpeng.tar.gz`。也可显式使用已导入的归档、目录或用户补包。

DevKit 安装在 `$TASK_ROOT/work/packages/devkit/`，实际来源、配置版本、启动器绝对路径和能力探测结果写入 `$TASK_ROOT/work/control/devkit-source.json`。用 `--help` 核对能力，按实际制品记录版本证据，并通过该版本的顶层启动器执行 `porting pkg-mig`。

**Vineflower**

按 `vineflower-<version>.jar` 复用工具包，任务已有可用 JAR 时直接使用。反编译操作见 `references/planning.md` 的“JAR/WAR 改造”。

## 4. 最终 Java 制品扫描

扫描实际待部署的 JAR/WAR，输出 CSV。每次使用独立扫描目录。制品改变后重新构建、扫描，再部署。

| 结果 | 处理 |
| --- | --- |
| 退出码为 `0` | 扫描通过，可直接进入后续步骤。CSV 明细仅用于解释非零退出码。 |
| 非零且本轮明细已兼容 | 可继续，保存返回码和报告。 |
| 有可兼容项 | `NEEDS_AGENT_FIX`，按建议适配、重建并重扫。 |
| 待确认或不兼容项 | 在结果汇总列出依赖、建议及报告。由 `notice_checks` 关联验证这些依赖的业务探针，或在人工验证后登记对应事项。未完成时交付状态为 `PARTIAL`。 |
| 非零且明细为空 | 本轮 `*_zh.csv` 同时具备有效表头和独立的成功任务状态时接受。 |
| 缺报告、无表头、缺成功状态或未知明细 | 扫描失败。仅使用当前任务、当前轮次的报告。 |

非零返回码不能单独解释成成功，建议栏的文本也不能替代任务状态。扫描证据与最终业务验收分别保留。

## 5. 运行进度

`execute` 按组件依赖顺序执行。一个组件的步骤与验收通过后继续其依赖方。进度写入 stderr 和 `$TASK_ROOT/runs/<run_id>/progress.jsonl`，长命令周期输出 `COMMAND_RUNNING`。

| 状态 | 处理 |
| --- | --- |
| `RUNNING` | 查看当前操作或验收进度 |
| `SUCCESS` | 本次可执行范围已通过，核对 `completion` 及待验收项 |
| `INTERRUPTED` | 当前执行被中断或步骤超时，核查进程和已发生的变更，再预览恢复 |
| `FAILED` / `BLOCKED` | 根据失败证据或未满足的条件诊断 |
| `NEEDS_AGENT_FIX` | 根据扫描或执行证据修复后继续 |
| `WAITING_USER` | 交由用户补件、作出必要决定或处理重试耗尽等问题 |

将 `TASK_ID` 设为实际任务 ID，查询当前步骤、步骤计数和本轮 `progress_file`。

```bash
python3 "$FRESH_INSTALL_CLI" status --task-id "$TASK_ID" --summary
```

先用状态摘要定位失败项、最近执行轮及本轮日志。`timing` 记录单次 `execute` 调用的预检、步骤、验收和总耗时。每步用时见对应步骤记录。

长时间安装、下载和编译使用目标环境可持续运行的独立进程。优先使用已有的任务托管能力。支持后台进程的 Shell 中，也可从任务工作区用下列方式启动。使用凭据文件或恢复执行时，加入同一轮所需的相应参数。

```bash
cd "$TASK_ROOT/work" || exit 1
RUN_LOG="$TASK_ROOT/work/logs/execute-$(date +%Y%m%d-%H%M%S).log"
nohup python3 "$FRESH_INSTALL_CLI" execute --plan "$PLAN_FILE" --yes --summary \
  </dev/null >"$RUN_LOG" 2>&1 &
```

分别查询 `status --summary` 和当前步骤日志，避免在状态查询的同一命令中长时间休眠。向用户提供任务 ID、当前步骤和日志位置，并持续跟进至终态。任务阻塞、失败或中断时，按 `references/recovery-and-delivery.md` 的“修复与恢复”处理。

## 6. 组件验收

- 按已确认的 `verify` 检查实际发布制品、运行版本、进程和端口，再按业务入口、认证、数据和流程取证。检查类型和参数见 `references/plan-fields.md` 的“验收字段”。
- HTTP 探针记录请求地址、最终地址和重定向链。按接口约定检查状态码及正文、JSON、媒体类型、大小或文件特征。图片探针提供响应条件证据，浏览器交互按下节取证。
- 服务启动后，先用服务管理器检查实际进程状态，再进入 HTTP 就绪等待。服务已退出、进入失败终态或启动日志已出现配置、依赖错误时，在用到它的步骤报告该证据。等待时限按目标服务实测启动时间设置。
- 验收业务正文用稳定结构或实际字段。压缩 HTML 需要允许等价的属性引号和空白，JSON 和构建清单用对应解析器。按 `references/plan-fields.md` 中的重试字段区分暂时不可用和已返回的断言错误。以当前 `run_id` 的实际检查结果为准。

## 7. 浏览器与客户端访问

对 `deployment_contract.access` 中 `scope=client` 的入口，从规划开始核对客户端到服务的完整路径。目标机内使用的管理、后端和数据库端口按计划保留其访问范围。

### 计划审阅前核对端口与规则

**确认入口**。从浏览器实际使用的 URL 确定主机、协议、对外 TCP 端口和路径。URL 省略端口时，HTTP 为 80，HTTPS 为 443。经反向代理或负载均衡时，分别核对对外入口和后端监听。服务尚未启动时，先审阅配置，启动后再检查监听。

```bash
ss -ltnp
ip -br addr
```

**核对生效规则**。查清客户端来源和访问路径。使用 firewalld 时先检查运行状态。将 `FW_IFACE` 设为入口网卡，查询活动 zone、网卡绑定和默认 zone。

```bash
firewall-cmd --state
firewall-cmd --get-active-zones
firewall-cmd --get-zone-of-interface="$FW_IFACE"
firewall-cmd --get-default-zone
```

结合客户端源网段与上述结果确定 `FW_ZONE`，检查规则、服务和适用策略。

```bash
firewall-cmd --zone="$FW_ZONE" --list-all
```

其他环境检查实际使用的 nftables、iptables 或 UFW 规则。云安全组、负载均衡、网络 ACL 和映射端口由相应责任方核对。

**编制变更步骤**。需要放行时，在对应 `access` 的 `network` 中记录入口、TCP 端口、客户端来源、负责方、zone 或策略及是否持久化。将变更写成独立 `command` 步骤，审阅时展示规则、原状态、影响范围和撤销方式。放行限于已确认的端口和来源，保留其余访问规则。端口或规则检查安排在客户端入口验收之前。缺少权限或外部配置时，在 `network` 写明责任方及待处理动作，随待验收项交付。

### 已授权的 firewalld 放行示例

将下列示例用实际批准的 zone、地址族、客户端网段和入口端口填入计划。需要系统权限时声明 `requires_root`。在计划中分开声明写入规则和验收查询，运行态查询成功后再验收服务。

```bash
FW_RULE="rule family=\"$FW_FAMILY\" source address=\"$CLIENT_CIDR\" port port=\"$ENTRY_PORT\" protocol=\"tcp\" accept"
firewall-cmd --zone="$FW_ZONE" --add-rich-rule="$FW_RULE"
firewall-cmd --zone="$FW_ZONE" --query-rich-rule="$FW_RULE"
```

需跨重启生效且已授权时，对同一条规则另加 `--permanent` 执行写入和查询，同时核对当前生效的运行态规则。撤销时按原状态对本次新增的规则使用 `--remove-rich-rule`。 [firewall-cmd 手册](https://firewalld.org/documentation/man-pages/firewall-cmd) · [运行态与永久配置](https://firewalld.org/documentation/configuration/runtime-versus-permanent.html)

### 执行后核对浏览器访问

先核对实际监听、已生效的入口规则及服务端 HTTP，再从使用者所在网络用浏览器打开同一 URL，验证页面、登录及约定的业务操作。按 `references/recovery-and-delivery.md` 的“登记客户端访问”记录结果。

| 客户端现象 | 优先核对 |
| --- | --- |
| 连接超时 | 客户端 DNS 与路由、目标入口及其生效 zone、云安全组或上游 ACL 是否允许实际来源和端口。 |
| 连接被拒绝 | 进程及监听地址、代理是否启动、地址和端口是否一致，以及是否存在拒绝规则。 |
| 有 HTTP 响应但页面异常 | 反向代理、重定向、TLS、前端资源路径和 API 地址。 |

发现新变更时，把修复动作和范围写入计划并按恢复指引执行。服务端检查通过而客户端证据仍缺失时，交付保留客户端待验收项。
