---
name: migration-source-collector
description: X86 Linux 系统源端成分采集与迁移方案规划技能。提供源端系统成分采集、迁移范围确认、目标路线规划、Java应用识别与 SQL 适配决策能力，直接生成 migration-plan.json 及采集包。在需要将 X86 Linux 系统迁移至鲲鹏（aarch64）平台、需先在源端完成事实采集与迁移方案规划时触发。适用于 X86 Linux 系统的中间件、数据库、Java 应用及 JDK/JRE 成分采集；不用于目标端预检、迁移执行。
metadata:
  version: "1.0.0"
---

# X86系统成分采集

## 核心原则

- **唯一业务输出**：以 `assets/migration-plan-init.json` 为初始化文件生成 `migration-plan.json`，不生成 `migration-source.json` 或其他迁移计划副本
- **事实采集与方案规划**：在源端完成事实采集和迁移方案规划；采集阶段只写采集事实和路线候选，不替用户决策
- **强制交互门禁**：主流程阶段 4 至 7 是四个独立的强制交互门禁，每一步都必须收到用户针对本阶段的明确答复后才能进入下一阶段；模型只负责整理、分析和展示候选项，不得代替用户选择、不得将推荐项视为已确认、不得沿用历史答复或使用默认值代答、不得合并跳过任一阶段
- **非侵入式工作目录**：所有临时产物统一放到专用工作目录，不得在当前目录、`/tmp` 或 `/opt/kunpeng-migration/system_migration/collection` 之外创建 Agent 端或源端的配置、执行文件、日志和采集结果
- **计划填写规范**：新增或修改 `migration-plan.json` 字段前必须先读取 [references/migration-plan-guide.md](references/migration-plan-guide.md)；不得增加旧版本字段或另建 Schema、JSON 示例计划文件
- **广覆盖发现而非产品白名单**：先采集进程、端口、服务、软件包与文件事实，再聚合候选并由 LLM 分批识别。自动版本探测不是最终产品识别器；停止服务、自定义目录、未知产品和不支持迁移的产品都不得静默丢弃
- **容器内部署不采集**：容器（Docker/Podman/containerd/Kubernetes 等）运行时存储内的镜像层与可写层文件（`/var/lib/docker`、`/var/lib/containerd`、`/var/lib/containers`、`/var/run/docker` 等）不进行文件索引与制品采集，由采集器显式排除并记录为 `excluded`；容器清单 `containers.tsv` 仅作为宿主机事实保留，不生成迁移候选；容器内运行的应用与中间件不纳入候选识别与迁移计划。宿主机直接部署、以及容器挂载到宿主机的卷（bind mount）属于宿主机真实文件，仍按正常范围采集
- **事实与判定分离**：源端仅执行受限 shell 采集，不要求 Python；`scripts/discovery.py` 仅在 Agent 端运行。内部发现状态不是第二份迁移计划，`migration-plan.json` Schema 不变
- **证据预算与未知保留**：模型只读取 overview 和有界候选批次，不读取全量文件索引、软件包清单或配置。证据不足保持 unknown，路线不支持保持 unsupported；两者都保留在候选、架构和报告中，不得伪造版本、排除依据或用户确认。版本探测无法获取版本时，可从部署目录名中的明确版本模式兜底提取，并在判定理由中注明目录来源；目录名无可识别版本模式时仍保持 unknown
- **Java 应用以部署归属识别**：禁止把 classpath（cp）、dependencies 或每条 artifact 记录当作不同应用；一个应用可关联多个 `packages[]`，必须结合启动入口、部署根目录和用户确认建立归属。中间件的库、plugins/modules/bin 工具不是业务应用，库带 `Main-Class` 也不改变该归属。
- **migration_id 唯一复用**：初始化正式 `migration-plan.json` 时生成一次 `migration_id`，作为本次系统迁移的唯一标识；后续采集、目标预检和迁移执行均复用该值，不重新生成
- **汇总报告不含明细区**：`collection-report.md` 是采集汇总报告，只保留第 70 行之前的七节基础内容（采集概览、部署架构、已确认迁移范围、应用迁移方式、已确认迁移路线、已采集制品、目标侧待处理事项）；禁止将第 70 行之后的内容（发现候选明细表、排除项全量表、扫描缺口等 DISCOVERY 自动区域）写入报告。候选、排除、unknown/unsupported、缺口与真实确认等明细只保留在 `details/` 归档与内部持久状态中

---

## 整体流程

> **阶段 1（采集机器确认与计划初始化）** → **阶段 2（源端系统成分采集）** → **阶段 3（候选聚合、LLM 分批识别与受限补采）** → **阶段 4（迁移范围二次确认，强制交互门禁）** → **阶段 5（目标路线确认，强制交互门禁）** → **阶段 6（目标成份信息确认，强制交互门禁）** → **阶段 7（Java应用 与 SQL 适配确认，强制交互门禁）** → **阶段 8（报告生成与源端清理）** → **阶段 9（打包与最终校验）**

> **关键约束**：
> - 阶段 4 至 7 是四个独立的强制交互门禁，**未获得用户针对本阶段的明确答复前不进入下一阶段**
> - 模型只负责整理、分析和展示候选项，**不得代替用户选择**，不得将推荐项视为已确认，也不得沿用历史答复、使用默认值代答或合并跳过任一阶段
> - 交互必须调用**运行环境的交互式提问工具**，不得以纯文本输出代替（工具映射见「调起约定与跨助手适配」）

---

## 工作目录约定

**开始任务时固定设置 `WORK_DIR=/opt/kunpeng-migration/system_migration/collection`**，并创建以下目录；任务过程中不得更换。所有新建目录、日志、过程文件和输出信息统一放在该工作目录下。

```bash
WORK_DIR=/opt/kunpeng-migration/system_migration/collection
mkdir -p $WORK_DIR/{work,logs,credentials,runs}
```

| 目录 | 用途 |
|------|------|
| `work/` | 配置、补充计划和临时执行文件 |
| `logs/` | 每一步命令的标准输出和错误日志 |
| `credentials/` | Linux 上的加密 SSH 凭据 |
| `runs/` | RUN_DIR、migration-plan.json 和最终采集包 |

将 `remote-hosts.conf`、`collector.env` 和补充采集计划放在 `$WORK_DIR/work`；每次执行脚本时使用 `> $WORK_DIR/logs/<步骤名>.log 2>&1` 保存完整输出，命令结束后从该日志读取结果，不得只保留在前端终端。设置 `OUTPUT_DIR=$WORK_DIR/runs`、`--local-output $WORK_DIR/runs` 和 Linux 下的 `CREDENTIAL_STORE=$WORK_DIR/credentials`。SSH 源端暂存根目录固定为 `/opt/kunpeng-migration/system_migration/collection/remote`。不得在当前目录、`/tmp` 或 `/opt/kunpeng-migration/system_migration/collection` 之外创建 Agent 端或源端的配置、执行文件、日志和采集结果。

---

## 命令执行约定

- **bash 超时 ≥ 30 分钟**：执行本 Skill 的 bash 命令必须设置至少 1800 秒（30 分钟）的工具超时。远程采集、制品回传同步（sync/cleanup 快照）、受限补采和打包都可能远超平台默认超时，被截断会留下半成品状态并连锁失败。任何一条命令都不得依赖默认超时；若单条命令确实无法在预算内跑完，先记录已落地结果再分步继续，不得用静默重试掩盖截断。
- **密码输入统一**：远端密码认证优先执行 `credential-set --password-stdin` 一次性加密存证，后续 `collect / supplement / sync / cleanup` 一律复用已存证凭据，避免每次重新认证带来的首拉失败及其连锁。确需使用临时明文密码（不存证）时，统一通过标准输入传递：`printf '%s\n' "$PASSWORD" | sshpass -d 0 ssh/scp ...`；禁止 `sshpass -p` 命令行参数、`-e` 环境变量或临时明文密码文件。密码不得复述、不得写入配置、报告、环境变量、命令参数及临时明文文件。

---

## 计划初始化与填写规范

初始化文件：

```text
assets/migration-plan-init.json
```

新增或修改 `migration-plan.json` 字段前必须先读取 [references/migration-plan-guide.md](references/migration-plan-guide.md)。该 MD 明确采集阶段可更新和只读的字段范围及填写规则。它不参与运行期解析，也不是第二份迁移计划。运行期唯一业务计划仍为 `<RUN_DIR>/migration-plan.json`。

初始化正式 `migration-plan.json` 时生成一次 `migration_id`，作为本次系统迁移的唯一标识；后续采集、目标预检和迁移执行均复用该值，不重新生成。

开始新任务时执行：

```bash
python3 scripts/migration_plan.py init \
  --init-file assets/migration-plan-init.json \
  --output <RUN_DIR>/migration-plan.json \
  --details-archive details/devkit-source-scan-details.tar.gz
```

不得增加旧版本字段或另建 Schema、JSON 示例计划文件。字段填写必须遵循 [references/migration-plan-guide.md](references/migration-plan-guide.md)。


## 主流程

### 阶段 1：采集机器确认与计划初始化

- 用户未指明采集机器时，先询问并取得明确答复；不得自行假定采集 Agent 本机。确认本机采集或 SSH 远程采集。
- 按「计划初始化与填写规范」执行 `scripts/migration_plan.py init`，以 `assets/migration-plan-init.json` 初始化 `<RUN_DIR>/migration-plan.json` 并生成唯一 `migration_id`。

### 阶段 2：源端系统成分采集

- 执行 `scripts/collect.sh` 或 `scripts/remote-collect.sh`，默认要求采集文件系统保留 10 GiB 可用空间。SSH 远程采集必须通过 `--local-output /opt/kunpeng-migration/system_migration/collection/runs` 指定 Agent 端目录，不得使用当前工作目录推导输出位置；远端用户非 root 且无免密 sudo 权限时给出警告并终止，结果回传后必须通过 SHA-256 一致性校验。本条命令执行需按「命令执行约定」设置至少 30 分钟的 bash 超时。密码凭据预检无需 TTY；凭据缺失时，Agent 必须调用运行环境的交互式提问工具发起单项问题，让用户通过自定义答案（Other/Type something）输入密码，不得以普通文本要求用户回复密码并结束当前执行。取得输入后通过标准输入传给 `credential-set --password-stdin`，加密保存成功后自动继续采集。`remote-collect.sh` 内部已统一使用 `printf '%s
' "$PASSWORD" | sshpass -d 0 ssh/scp` 传递临时密码，Agent 不得另起 `-p` 参数或明文文件等输入方式。`--credential` 必须与主机配置中的 `credential_id` 一致；不得复述密码或将其写入配置、报告、环境变量、命令参数及临时明文文件。

### 阶段 3：候选聚合、LLM 分批识别与受限补采

> 阶段 2 保留原事实采集 `collect.sh`（含首轮版本探测、制品采集和文件索引），同时接收广覆盖原始事实。阶段 3 不把原有固定产品探测结果当成全量识别结论；先在 Agent 端聚合所有候选。

**Agent 端发现闭环（强制）**：

1. 执行 `python3 scripts/discovery.py build --run-dir <RUN_DIR> --batch-size 20 --max-batch-chars 24000 --max-card-chars 3000`。首次 build 默认预算为 20/24000/3000；预算持久化，后续无预算参数的 build（含 cleanup）复用已有预算。只能按上下文窗口减小或显式调整，不可通过直接读取全量索引/配置绕过预算。
2. 总览与 validate 输出仅为有界预览，不是全部缺口/批次已展示的证明。使用 `python3 scripts/discovery.py overview --run-dir <RUN_DIR> --section batches --offset 0 --limit 10 --max-chars 6000` 与 `--section gaps` 分页读取，按返回的下一 offset/分页信息继续到完成，逐项覆盖全部批次与缺口；禁止直接读完整 overview.json 或全量 JSONL。按批次页给出的路径读 `batches/*.json`，单次只加载一个有界批次。卡片不足时执行 `python3 scripts/discovery.py evidence --run-dir <RUN_DIR> --candidate-id <实际ID> --offset 0 --limit 5 --max-chars 6000` 按候选限量取证，再按返回的分页信息继续；每次输出计入上下文预算，不直接读取全量 evidence/candidates JSONL 或 state.json。卡片截断、扫描范围不足、权限/工具缺失必须作为缺口保留，不能视为未安装。
3. 对当前 batch **全部**候选输出 JSON `{ "batch_id": "<实际批次ID>", "results": [...] }`，保存到 `$WORK_DIR/work/analysis-<batch_id>.json`，再执行 `python3 scripts/discovery.py ingest --run-dir <RUN_DIR> --input <analysis.json>`。不得漏项、复用旧 revision 或引用不存在的证据。
4. 每个 result 包含 `candidate_id`、`revision`、`category`、`product`、`version`、`evidence_refs`、`disposition`、`reason`、`requested_evidence`。`disposition` 仅为 `recognized/excluded/needs_evidence/needs_confirmation`。产品或版本未知不得猜测；unsupported 是迁移支持情况，不是排除理由。证据不足选 `needs_evidence`，仍有范围决策选 `needs_confirmation`，排除必须有可核验理由。`category` 仅允许 `middleware/database/application/runtime/component/service/frontend/source/business_data/log/unknown`；备份/历史副本不是合法 category，不得填写 backup，应使用适当分类及 `excluded` + 有证据的 `reason`。产品/版本未知填写 `unknown`，字段类型以批次和 CLI 校验契约为准。纠正已 ingest 判定时使用 `ingest --run-dir <RUN_DIR> --input <analysis.json> --replace`，仍提交当前 batch 全部结果；reason 明确新证据或真实用户确认依据，不能为通过校验随意改判，替换不代替 `confirm` 且相关确认可能失效。
5. 所有批次 ingest 后执行 `python3 scripts/discovery.py validate --run-dir <RUN_DIR>`，再执行 `python3 scripts/discovery.py requests --run-dir <RUN_DIR> --output $WORK_DIR/work/supplement.tsv`。模型只声明结构化证据请求，不可生成任意 shell、命令替换、脚本或自由查询命令。
6. 远程执行 `sh scripts/remote-collect.sh supplement --hosts <remote-hosts.conf> --run-dir <RUN_DIR> --plan $WORK_DIR/work/supplement.tsv`（包含回传同步）；本地执行 `sh scripts/supplement.sh --config <collector.env> --run-dir <RUN_DIR> --plan $WORK_DIR/work/supplement.tsv`。可用动作是受限的 `READ_TEXT/READ_MANIFEST/LIST_PATH/QUERY_PACKAGE` 与原 `INDEX_PATH/COPY_FILE/PACKAGE_PATH/COLLECT_LOGS`。读文本、归档清单、目录和包查询均须遵守字节、行数、目录深度和请求数量上限，拒绝敏感文件、越界路径、任意 shell 和任意包命令。
7. 同步完成后重新 `build`，只处理需要新判定的当前 revision，重复批次读取 → ingest → requests。最多执行 **3 轮补采**；一轮后无新增有效证据或无候选状态进展即停止重复请求，记录缺口，unknown 不变成 excluded。需要继续时必须先取得用户新授权并明确新的轮数预算。

**阶段 3 刚性约束（防止硬编码替代与漏识别）**：

- **禁止用硬编码脚本替代 LLM 逐批识别**：识别必须逐批读取 `batches/*.json`，对每个候选基于其证据与分析逐一输出判定与理由。禁止自写路径/关键字批量打标脚本（如 `analyze_batches.py` 之类按组件名硬编码打标）套用 ingest 输出；硬编码识别无法发现多实例、未知产品或自定义目录安装（如 `/opt/redis7`、`/opt/resin-pro-*`、`/home/<user>/*` 下的手动安装），其出现的 `needs_evidence requires a request` 等校验错误不得通过降低判定质量绕过，必须返回逐批 LLM 识别并给出符合契约的 `requested_evidence`。`collect-versions.sh`/`collect-artifacts.sh` 等事实层脚本只能作为重新 build 前的辅助复探，不得替代逐批识别。
- **`needs_evidence` 必须走受限补采闭环**：证据不足的候选必须按契约提供 `requested_evidence`（目标路径须为候选 `observed_paths`/`observed_roots` 内路径，或 `supplement.sh` 的 `SUPPLEMENT_ALLOWED_ROOTS`（默认含 `/opt:/usr/local:/home:/srv:/app:/apps:/data:/etc:/var/www:/var/lib`）下 `safe_path` 允许的具体路径；宽带根如 `/` 本身不允许），随后 `requests` → `supplement`/`remote-collect.sh supplement` → 重新 `build` → 再判定，循环至多 3 轮。不得把 `needs_evidence` 静默降级为 `recognized`/`excluded` 或依赖 `accept-gaps` 自动消除。
- **缺口必须逐项核查后方可接受**：`validate`/`overview` 只给有界预览。执行 `accept-gaps` 前必须用 `overview --section gaps` 分页读尽全部 `coverage_gaps`，对每个 `file-index` root 的 `missing`（路径不存在）、`excluded`（被裁剪策略命中）、`partial`（深度/类型/预算受限）、`truncated`（超时/超预算）状态逐项判定是否属于真实漏采（如 `/home`、版本化安装目录、被文件类型过滤略过的关键路径）；可补采的一律先经 `requests`/`supplement` 补取，只有用户明确接受当前覆盖范围后才执行 `accept-gaps --reason <真实用户答复>`。
- **缺口 root 与扫描范围**：`collect.sh` 的 `file-index` 显式扫描根默认覆盖 `/etc`、`/app /apps /opt /usr/local /srv /var/opt /data /home` 及各进程/服务工作目录；未列出的关键自定义根（如 `/home/<user>` 下的部署）应通过配置 `SCAN_ROOTS`/`SOURCE_ROOTS` 显式补充，配置内根不会被扫描预算裁剪。版本化/用户目录下手动安装的组件（如 `/opt/redis7/bin/redis-server`、`/home/<user>/redis*/bin/redis-server`）由 `component_probe_path` 白名单与 `collect-versions.sh` 的 standalone 探测覆盖而无需运行进程。容器运行时存储目录（`/var/lib/docker`、`/var/lib/containerd`、`/var/lib/containers`、`/var/run/docker`）由策略显式排除（`excluded`），属预期范围而非漏采，不视为扫描失败；容器内部署不生成迁移候选。

内部持久状态固定为 `details/internal/scan-results/discovery/{evidence.jsonl,candidates.jsonl,overview.json,batches/*.json,analysis/}`。聚合、判定、缺口和真实确认必须可恢复；后续报告从这些持久结果生成，不从模型会话记忆生成。补采同步必须保留 Agent 端 discovery、正式计划和报告；新 collect/import 则不沿用旧判定。

以下是事实层辅助脚本，按需执行后必须重新 build，不可直接替代批次识别：

**1. `collect-versions.sh`**——重新探测组件版本（发现新进程或需复探时重跑）：

```bash
sh scripts/collect-versions.sh --run-dir <RUN_DIR>
```

- 读取：`process-details.tsv`、`process-args.tsv`（阶段 2 产出）
- 写入：`component-versions.tsv`
- 版本探测顺序为可执行文件版本、包归属版本、产品元数据；均未命中时从部署目录名兜底提取版本（`detection_method=directory-name-fallback`，`raw_output` 记录来源目录），目录名无可识别版本时保持 `UNKNOWN`，不得凭产品名猜版本

**2. `collect-artifacts.sh`**——`file-index.tsv` 更新后重跑，重新采集配置、JAR/WAR 组件和前端资源：

```bash
sh scripts/collect-artifacts.sh --config <collector.env> --run-dir <RUN_DIR>
```

- 读取：`component-versions.tsv`、`file-index.tsv`（两者必须存在）
- 覆盖写入：`collected-artifacts.tsv`、`artifact-summary.env`，真实可交付制品复制到 `details/artifacts/`；classpath 默认仅登记事实，不自动复制。
- Java 内部事实：`java-launches.tsv`（`pid/component/launch_mode/entry_point/working_directory/deployment_root`）和 `java-classpath.tsv`（`pid/component/deployment_root/path/role`）。`role` 区分 `dependency` 与 `middleware_library`；真实 `java -jar` 的入口包才是直接启动的 primary，应用参数中的其他 JAR 不得因此成为 primary。主类启动按部署根目录关联应用，不按 cp JAR 拆成独立候选；同一共享 JAR 可关联多个进程而不重复自动复制。
- 前端资源：Nginx `root`/`alias` 指向的静态目录、Spring `web.resources.static-locations` 指定的 `file:` 目录、Java 应用部署目录旁的 `static`/`public`/`dist` 等前端目录，打包为 `details/artifacts/frontend/` 下的归档，并在 `collected-artifacts.tsv` 记录为 `frontend` 类别

**3. `supplement.sh`**——按补充计划采集额外文件（配置、日志、归档等自动采集遗漏项）：

```bash
sh scripts/supplement.sh --config <collector.env> --run-dir <RUN_DIR> --plan <supplement-plan.tsv>
```

- 读取：`--plan` 补充计划 TSV、`--config` collector.env
- 追加写入：`file-index.tsv`、`collected-artifacts.tsv`，复制文件到 `details/artifacts/`


**调用顺序约束**：

- `collect-versions.sh` 必须先于 `collect-artifacts.sh`——后者依赖前者产出的 `component-versions.tsv` 做组件识别
- `supplement.sh` 追加写入 `collected-artifacts.tsv`，`collect-artifacts.sh` 覆盖写入——若两者都执行，`supplement.sh` 应在 `collect-artifacts.sh` 之后运行，避免补充条目被覆盖
- 典型顺序：`collect-versions.sh` → `collect-artifacts.sh` → `supplement.sh`

### 阶段 4：迁移范围二次确认（强制交互门禁）

- 对 overview 的 gaps/batches 分页逐项遍历（总览预览不能替代完整覆盖），从持久发现状态向用户展示**全部候选**（含应用、JDK/JRE、unknown、unsupported、排除项），逐项列出产品/版本、证据引用、判定理由、补采结果和扫描缺口，不能只展示已识别或支持的组件。**确认单元为「产品 + 版本」**：同一产品存在多个版本时，每个版本都是独立候选，必须分别展示、分别让用户选择，不得把同产品多版本合并成一个确认项或一次代选（例如 Redis 3.2.12 与 7.2.5、多个 JDK 版本各自独立确认）。
- 有缺口时明确询问是否补采或接受当前覆盖范围；只有用户明确接受后才执行 `python3 scripts/discovery.py accept-gaps --run-dir <RUN_DIR> --reason <真实用户答复>`，保存真实答复。不得以“用户已确认”等模型自写理由冒充答复；拒绝接受时回到受限补采并重新 build/识别，无法补采则保留当前任务等待决策，不能交付为完整扫描。
- 最终所有当前 revision 候选都必须有有效处理结果。`needs_evidence` 不可用接受 gaps 自动变成 recognized/excluded；证据已无法补齐时保留 unknown，并由用户显式确认该候选是否纳入当前范围，按 discovery CLI 的确认契约持久化为范围待确认/已确认结果。`needs_confirmation` 只有在用户明确确认具体候选及范围、并将真实答复与候选 revision 关联持久化后才能通过最终校验；接受扫描 gaps 不等于确认候选。
- 用户明确回答后将 `{ "reason": "<真实用户答复>", "decisions": [{ "candidate_id": "<实际ID>", "revision": "<当前revision>", "in_scope": true }] }` 保存为 `$WORK_DIR/work/confirmation.json`，执行 `python3 scripts/discovery.py confirm --run-dir <RUN_DIR> --input $WORK_DIR/work/confirmation.json`。`in_scope` 必须是 JSON 布尔值，逐项忠实映射真实答复（不纳入使用 false），不得自写默认决定。**同产品不同版本对应各自的 `candidate_id`，必须逐条真实记录每个版本的答复，不得合并成单条决定或用某一版本的答复代答其他版本**。final 要求每个 `needs_confirmation` 有匹配当前 revision 的持久确认；revision 变化或替换分析失效后必须重新询问。
- 取得用户本阶段二次确认后才写入对应 `route` 数组；unknown/unsupported 继续保留在内部与报告，不新增迁移计划字段、不捏造可执行路线。应用即使确认纳入也必须有真实采集到的 JAR/WAR 才能进入计划。

### 阶段 5：目标路线确认（强制交互门禁）

本阶段分两步串行，**先确认目标产品与版本，再基于已确认的目标产品查询安装包**。**对阶段 4 确认纳入范围的每个「产品 + 版本」候选分别执行本阶段全部确认步骤**：同一源产品存在多个版本时，逐个源版本独立查询路线、独立向用户选择目标产品/目标版本/目标 OS 安装包，不得把同产品多版本合并成一个路线确认项，也不得沿用或复用另一版本的确认结果。

**步骤 5.1 确认目标产品与版本**：根据源组件的**具体源版本**查询 [references/migration-route-reference.md](references/migration-route-reference.md)，获取支持的候选目标产品和目标版本，通过调用运行环境的交互式提问工具向用户确认：
   - 仅存在一条明确路线时，生成并展示待用户确认的推荐路线；
   - 存在多个目标产品或目标版本时，向用户展示全部有效候选路线并取得用户选择；
   - **每个源版本分别执行以上确认**：同产品不同源版本即使映射到同一目标产品，也必须分别取得用户对本版本目标产品与目标版本的确认，写入各自 `target.product` 与 `target.version`，不得合并或复用其他版本的确认。

**步骤 5.2 确认目标安装包**：**以步骤 5.1 已确认的该源版本的目标产品和目标版本**重新查询 [references/migration-route-reference.md](references/migration-route-reference.md)，获取该目标产品的 License 要求、安装包 URL 模板及可选目标 OS 包，通过调用运行环境的交互式提问工具向用户确认：
   - 同一目标产品和版本存在多个目标 OS 安装包时，取得用户目标 OS 选择并写入对应实际 `file_name`，不得使用通用文件名；目标产品为 openGauss 时改为按下一条执行；
   - 目标产品为 **openGauss** 且存在多个目标 OS 构建包时：必须先按 [references/migration-route-reference.md](references/migration-route-reference.md) 的 openGauss 专属自动探测规则**静默探测目标迁移机器 OS/glibc 并自动匹配唯一构建包**（探测过程用户无感知），再把该包作为**唯一推荐**展示给用户确认：不得把候选包列表交给用户选择、不得要求用户自行查询 glibc、不得向用户展示 glibc 区间或依赖补装（如 readline 7）等部署细节（依赖补装由部署阶段自动处理）；仅当探测失败无法唯一匹配时，才按该规则退回候选列表；确认后写入对应实际 `file_name`，不得使用通用文件名；
   - **安装包来源必须基于已确认的目标产品查询，不得使用源产品的安装包信息**（例如源 MySQL 迁移至目标 DM 时，安装包来源须查 DM 的包与 URL，不得展示 MySQL 的）；
   - **每个「产品 + 版本」候选的安装包分别确认**：同产品多版本各自确认目标 OS 与对应实际 `file_name`、`download_url` 等字段，不得用某一版本的安装包代填其他版本；
   - 确认后写入 `packages[]` 的 `file_name`、`download_url` 等字段。

### 阶段 6：目标成份信息确认（强制交互门禁）

- 基于阶段 5 已确认的目标产品与版本，通过调用运行环境的交互式提问工具向用户逐项询问安装包来源（系统仓库 / URL 下载 / 人工提供），取得用户明确答复后写入组件 `packages[]` 的 `source_type`、`status` 等字段。**安装包来源选项必须对应已确认的目标产品，不得回退至源产品**。

### 阶段 7：Java 应用  与 SQL 适配确认（强制交互门禁）

- 对每个 Java 应用，通过调用运行环境的交互式提问工具确认并写入可迁移的 JAR/WAR 组件及 SQL 适配决策：
   - 先确认应用部署根目录、启动入口以及每个组件的归属，再确认 `packages[]`；同一应用的多个包归入同一个应用条目，不得按 cp/dependencies/artifact 数量拆应用。cp 中的应用组件、共享依赖、中间件插件必须分别核实角色，只有经确认并实际补采交付的应用组件才填写对应应用的包路径。
   - 主类（mainclass）启动但 owner/部署归属缺失时，保持 unknown/待确认，先受限补采启动脚本、部署结构或元数据，再取得用户明确确认；不得用库的 `Main-Class` 推断独立业务应用，不得凭空填写包路径。Tomcat/Elasticsearch 等的 lib/plugins/modules/bin 不作为业务应用；webapps 下真实 WAR 和显式 `-jar` 启动的真实业务包（即使位于 lib）仍须保留。
   - `packages[]`：至少包含一个实际采集到的 JAR/WAR 组件；
   - `packages[].local_path`：必须填写组件在采集交付中的真实路径，不允许为空；
   - `frontend_resources[]`：应用存在采集到的前端静态资源（HTML/CSS/JS 等）时，确认并写入随应用迁移的前端资源（`source_path`、归档 `local_path` 与 `served_by`，按 [references/migration-plan-guide.md](references/migration-plan-guide.md) 填写）；未采集到前端资源时不写该字段，目标端也不进入前端检查/部署流程；
   - `application_sql_migration.requires_sql_adaptation`：是否调用 SQL 改造流程；
   - `application_sql_migration.selected_route`：需要 SQL 改造时，先通过调用运行环境的交互式提问工具确认应用使用的源数据库，再按以下规则交互并填写用户确认的 `<源数据库> -> <目标数据库>`：
     - `route.database` 非空时，把与该应用对应的数据库迁移目标作为默认推荐，同时展示 [references/migration-route-reference.md](references/migration-route-reference.md) 中该源数据库的其他候选，并允许用户自定义输入；
     - `route.database` 为空时，根据该参考文件展示源数据库的全部默认候选，不替用户选择，并允许用户自定义输入。

### 阶段 8：报告生成与源端清理

- Agent 使用现有模板生成 `collection-report.md` 的原七节基础内容和 `details/internal/architecture-summary.json` 的 components/relations（关系必须有证据），仅利用 overview、批次和 evidence 限量输出；不得读取全量 state/JSONL 手动复制候选或计算 hash。禁止将发现候选明细表、排除项全量表、扫描缺口等 DISCOVERY 自动区域写入 `collection-report.md`；候选、排除、unknown/unsupported、缺口与真实确认等明细仅保留在 `details/` 归档与内部持久状态中。
- 基础内容完成、真实确认持久化后，执行 `python3 scripts/discovery.py render --run-dir <RUN_DIR>`。render 保留 Agent 原七节和架构 components/relations，仅确定性刷新架构 discovery 结构、报告自动区域及指纹，完整保留所有候选、排除、unknown/unsupported、缺口和确认。自动区域不由模型填写或改写。架构 discovery.budget 映射 state.build_budget，预算持久状态字段统一为 build_budget。
- 顺序必须为基础报告/架构 → render → `python3 scripts/discovery.py validate --run-dir <RUN_DIR> --final` → cleanup（远程）→ package。render 不替代真实用户确认或 final 校验。
- SSH 远程采集必须等最后一次补采与同步完成，重新 build、处理新 revision 并通过 `discovery.py validate --final` 后才允许 cleanup。cleanup 还会做最后一次同步、保留预算的 build、final 和完整交付校验（报告/架构一致性、计划 collector 契约、计划引用路径、全部已采制品存在性及 size/SHA-256）；只校验门禁在这些检查全部完成后才退出，无归档创建或业务计划回写。缺失、损坏制品或契约错误时保留源端；候选 revision、确认或缺口变化导致报告过期时也必须返回，不删除源端，回到阶段 3/4 并重新生成报告。报告过期后由 `render --run-dir <RUN_DIR>` 自动刷新 discovery/报告自动区域和指纹，再 validate；不得让 LLM 读取全量状态、复制全部候选或手动 hash。不能提前删除。打包前执行 `scripts/remote-collect.sh cleanup --hosts /opt/kunpeng-migration/system_migration/collection/work/remote-hosts.conf --run-dir <RUN_DIR>`，删除源端本次采集结果和暂存目录；本机采集无需执行。清理失败时不得忽略或继续打包。

### 阶段 9：打包与最终校验

- 执行 `scripts/package.sh`。存在内部 discovery 时必须调用 `discovery.py validate --final`，校验全部当前候选已处理、缺口和范围已真实确认以及架构候选清单完整；无 discovery 的旧采集包保持原兼容逻辑。脚本回写 `source_environment.collection_package` 与 `source_environment.details_archive`，校验计划后生成最终采集包。

---

阶段 4 至 7 的"确认"均指用户二次确认（约束见「核心原则」与「整体流程」）。每一步都向用户展示当前阶段的候选信息，收到明确答复后才进入下一阶段；交互必须调用运行环境的交互式提问工具（工具映射见「调起约定与跨助手适配」）。等待答复时仅暂停在当前门禁，保留 `WORK_DIR`、`RUN_DIR` 和已完成结果，不得退出或结束当前任务，也不得把等待视为失败；收到答复后在同一任务中从当前门禁自动续跑，直至下一门禁或流程完成。

---

## 调起约定与跨助手适配

阶段 4 至 7 的"确认"一律调用**运行环境的交互式提问工具**提交结构化 question（含 `id`/`prompt`/`options`）并阻塞等待用户真实回复，**不是在回复正文里打问句**。工具按所用运行环境映射，不得以纯文本输出代替：

| 编程助手 | 交互式提问工具 |
|----------|----------------|
| Claude Code | `AskUserQuestion`（阻塞） |
| Trae | `AskUserQuestion` |
| CatPaw IDE | `AskQuestion` |
| OpenCode | `question` |

> 本 Skill 正文一律用「调用运行环境的交互式提问工具」「向用户提问」等语义动词表述，运行时按上表映射到所用助手的对应工具。其中「确认」是唯一可能被纯文本输出"假装"完成的动作——**必须落到上表工具，不得用回复正文代替**。每个独立决策点 = 一个 question 条目；单次提问上限不足时（多数助手单次最多 4 个 question）分批提问，每批不超过 4 个。

对于"系统包安装组件"，阶段 4 仅确认是否迁移该组件，阶段 5 步骤 5.2 确认安装来源（须基于步骤 5.1 已确认的目标产品）。若用户选择系统仓库安装，则跳过阶段 6 的版本和 URL 确认，但仍正常回填 `packages[].version` 和 `download_url`；无法精确匹配版本时，使用路线表中同一目标产品的最高具体版本作为推荐版本。若选择 URL 下载，则正常进入阶段 6。

---

## 迁移计划填写规则

迁移计划填写规则见 [references/migration-plan-filling-rules.md](references/migration-plan-filling-rules.md)（含中间件和数据库、Java应用、迁移工具三部分的字段约束与行为规则）。逐字段 schema 规范见 [references/migration-plan-guide.md](references/migration-plan-guide.md)。

---

## 最终校验

```bash
python3 scripts/migration_plan.py validate \
  --plan <RUN_DIR>/migration-plan.json \
  --phase collector-final
```

最终交付至少包含：

```text
migration-plan.json
collection-report.md
details/devkit-source-scan-details.tar.gz
```

最终采集结果页面的第一行必须先展示 `migration-plan.json` 的绝对地址：

```text
migration-plan.json: <RUN_DIR>/migration-plan.json
```

然后再展示采集报告、详细归档和最终采集包等其他结果地址。

详细采集、路线和制品规则见 [references/collector-guide.md](references/collector-guide.md)。
