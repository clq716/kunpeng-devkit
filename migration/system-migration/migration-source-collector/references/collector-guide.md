# 源端采集执行指南

## 1. 采集边界

采集脚本只读取源端事实，不安装软件、不停止服务、不修改业务配置。数据库导出只有在用户明确授权后调用
`export-db.sh`。密码、Token、私钥和许可证内容不得写入JSON或报告。

## 2. 采集方式

本机使用 `collect.sh`，远程主机使用 `remote-collect.sh`。所有 bash 命令执行均须设置至少 30 分钟（1800 秒）的工具超时，采集、回传同步、补采和打包都可能远超平台默认超时，被截断会连锁失败；单条命令无法在预算内完成时先记录已落地结果再分步继续，不得用静默重试掩盖。远程连接优先使用密钥；使用密码认证且凭据尚未保存时，Agent必须调用前端内置 `question` 工具，让用户通过自定义答案（Other/Type something）输入密码，不得改为普通文本提问。取得输入后通过标准输入调用 `credential-set --password-stdin`，保存到 macOS Keychain 或 Linux GPG 加密凭据库后自动继续采集并后续复用，避免每次重新认证的首拉失败及其连锁。确需临时明文密码时统一使用标准输入 `printf '%s\n' "$PASSWORD" | sshpass -d 0 ssh/scp`，脚本已内置该方式，Agent 不得使用 `-p` 参数或临时明文密码文件。不得让用户另行执行命令后回复，也不得复述或生成临时明文密码文件。首轮采集后根据缺口调用 `collect-versions.sh`、`supplement.sh` 和
`collect-artifacts.sh`。远程采集必须显式传入 Agent 端绝对输出目录 `--local-output`。同一源IP的新结果替换旧结果；每次采集前清理脚本管理的异常残留临时目录，远端暂存目录按主机复用，不累计历史副本。

## 3. 成分确认

进程、端口、systemd、软件包、可执行文件、软件目录和 Java 启动命令需要相互印证。阶段 2 保留 `collect.sh` 原事实采集，广覆盖扫描不以固定产品白名单或运行中进程为边界。原 `primary/likely/candidate` 仅是制品采集提示，不是最终识别或迁移选择。停止服务、自定义软件目录、unknown 和 unsupported 都必须成为可追溯候选；JDK/JRE 统一归入中间件。只有用户二次确认且具备真实执行输入的项目进入 `migration-plan.json`。

版本事实优先来自可执行文件版本、包归属和产品元数据；仍无法获取时，从部署目录名兜底提取版本并记录 `detection_method=directory-name-fallback` 及来源目录。目录名没有可识别版本模式时保持 unknown，不得凭产品名猜测版本。

Java 应用必须按启动入口与部署归属聚合，禁止把 classpath（cp）、dependencies 或每条 artifact 当作不同应用。主类启动形成部署根目录候选，cp JAR 仅作关联证据；同一部署可有多个包，不同 cwd 或入口仍保留各自实例。旧 `java-classpath` 的 `application/candidate` 记录也不能重新解释为独立业务应用。

### 3.1 Agent 分批识别闭环

- `python3 scripts/discovery.py build --run-dir <RUN_DIR> --batch-size 20 --max-batch-chars 24000 --max-card-chars 3000` 聚合原始事实。只在 Agent 端依赖 Python，不向源端分发 `discovery.py`。首次默认预算 20/24000/3000，后续 build 不指定预算时保留持久预算（含 cleanup）；显式传参才调整预算。
- 卡片不足时使用 `python3 scripts/discovery.py evidence --run-dir <RUN_DIR> --candidate-id <实际ID> --offset 0 --limit 5 --max-chars 6000` 按需限量取证，按照返回分页信息继续；不得打开完整 candidates/evidence JSONL 或 state.json，取证输出也计入上下文预算。
- overview/build/validate 输出为有界预览，不能视为全部已覆盖。调用 `python3 scripts/discovery.py overview --run-dir <RUN_DIR> --section batches --offset 0 --limit 10 --max-chars 6000`，另以 `--section gaps` 页读缺口，按返回分页信息推进直到结束，逐项覆盖全部批次和缺口；不直接读取完整 overview.json/JSONL。只读取批次页给出的当前一个有界 `batches/*.json`，不读取全量 file-index、软件包清单或配置。预算是每批最多 20 个候选、24000 字符、每卡 3000 字符；按上下文窗口显式调小或调整，不通过直接读原始文件绕过。截断、无权限、工具缺失与覆盖不足都形成扫描缺口。
- 对每个 batch 的全部候选一次输出 `{ "batch_id": "<实际ID>", "results": [...] }` 并保存于 `$WORK_DIR/work`；调用 `ingest --run-dir <RUN_DIR> --input <analysis.json>`。每项包含 `candidate_id/revision/category/product/version/evidence_refs/disposition/reason/requested_evidence`；字段类型依 CLI 契约。`disposition` 仅允许 `recognized/excluded/needs_evidence/needs_confirmation`，不得引用假证据、漏候选或复用旧 revision。category 仅允许 `middleware/database/application/runtime/component/service/frontend/source/business_data/log/unknown`；备份/历史副本按真实类型分类并用 `excluded` 与证据 reason 表示，不能使用 backup category。
- 纠正已持久分析使用 `ingest --run-dir <RUN_DIR> --input <analysis.json> --replace`，仍提交当前批次全部 results，并在 reason 说明新证据或真实用户确认依据。不得为通过 final 而任意改判，替换需保留审计且不代替 confirm；受影响确认失效后需重新询问。
- 产品、版本和分类无证据时保留 unknown；unsupported 表示没有支持路线，不能因此排除发现候选。排除必须说明事实依据，不能把未知当作不是组件。应用识别和真实 JAR/WAR 采集是两件事，缺少组件时不能生成可执行应用计划。
- 所有批次 ingest 后运行 `validate --run-dir <RUN_DIR>`，再运行 `requests --run-dir <RUN_DIR> --output $WORK_DIR/work/supplement.tsv`。远程 `remote-collect.sh supplement` 自动执行并同步，本地使用 `supplement.sh`。随后重新 build、读取新批次、ingest；显式 sync 也必须随后 build。
- 默认最多 3 轮补采，一轮无新增有效证据或无状态进展即停止重复请求。记录仍未知的候选及请求失败/拒绝/截断原因；继续补采需用户授权新预算，不得靠重复循环伪造扫描完整性。

### 3.2 受限补采与持久状态

补采 TSV 使用 `action/category/source_path/reason` 四列（无标题行；字段中的制表符和换行必须拒绝或规范化）。新增 `READ_TEXT/READ_MANIFEST/LIST_PATH/QUERY_PACKAGE`，保留 `INDEX_PATH/COPY_FILE/PACKAGE_PATH/COLLECT_LOGS`。`QUERY_PACKAGE` 的 source_path 为严格校验的包名/已支持查询标识，不要求绝对文件路径；其他动作使用允许范围内的绝对路径。不得将请求解释成任意 shell、任意参数、命令替换或数据库查询。源端动作实现须限制文本字节/行数、归档清单数、目录深度/条目数和每轮请求数，过滤凭据/私钥/许可证等敏感内容，保留拒绝与截断事实。`READ_MANIFEST` 仅读取受限归档元数据，不执行或全量解压归档。

内部状态位于 `details/internal/scan-results/discovery/{evidence.jsonl,candidates.jsonl,overview.json,batches/*.json,analysis/}`；判定、revision、证据引用、缺口及用户原始答复必须持久化。此状态仅作内部证据，不改变迁移计划 Schema。远程 supplement/sync 保留 Agent discovery、正式计划、报告和架构摘要；原始事实、制品及源端审计仍由源端新结果整体替换。新 collect/import 不复用旧判定。

远程分发采用源端文件清单：五个 shell 入口、新增 `collect-*.sh` 事实模块，以及存在时的共享 `component-rules.sh/component-rules.tsv`。新增其他名称或子目录模块必须显式加入分发逻辑；不得上传 Agent Python/规划模块。整个 RUN_DIR 生成一次受保护的归档快照，对同一个归档计算 SHA-256 并回传校验，避免两次 tar 的时间戳/源事实变化造成不一致；tar 失败即停止。保留 `summary.txt` 哨兵，删除未落地 raw-facts-manifest 伪检查。解压前 Agent 检查路径边界并拒绝 symlink/hardlink/特殊文件，不允许覆盖工作目录外路径。该检查不要求源端 Python。快照传输后删除，源端最终事实留到 cleanup。

同一会话同步优先保留 Agent 的 discovery、计划、报告与架构；源端对应文件即使本地不存在也不接纳为 Agent 结果。拒绝本地状态软链接和包含软链接的状态树，不沿链接复制；原事实和制品仍来自已校验快照。新 collect/import 保持原生命周期，不复用旧判定。

### 3.3 全候选与缺口确认

阶段 4 展示所有候选（包括排除、unknown、unsupported）、当前证据与扫描缺口。用户明确接受覆盖缺口后才执行 `accept-gaps --run-dir <RUN_DIR> --reason <真实用户答复>`；不接受则返回受限补采。不得编造答复或把历史确认当本轮确认。缺口接受与候选范围确认是不同决策。

最终不得存在漏分析或旧 revision 判定；`needs_evidence` 要补采，无法补齐时保持 unknown 并提交用户范围决策，不能靠 accept-gaps 自动识别或排除。`needs_confirmation` 仅在真实用户明确确认具体 candidate/revision 的范围并按 CLI 契约持久化答复后可结束。真实答复保存为 `$WORK_DIR/work/confirmation.json`，结构为 `{ "reason": "<真实用户答复>", "decisions": [{ "candidate_id": "<实际ID>", "revision": "<当前revision>", "in_scope": true }] }`，调用 `python3 scripts/discovery.py confirm --run-dir <RUN_DIR> --input $WORK_DIR/work/confirmation.json`。不纳入用布尔 false，不能用字符串或默认答复；confirm 保存的 candidate/revision、布尔范围和真实 reason 才是授权记录。revision 变化或纠正判定使确认失效时重新询问；final 要求所有 needs_confirmation 有有效当前确认。报告保留所有未识别细节，不写入伪造产品/版本/路线。阶段 4 至 7 各自独立的交互门禁不因接受 gaps 而省略。

阶段 4 至 7 分别是强制交互门禁，每步必须得到用户针对本步的明确答复后再继续。等待答复时只暂停当前门禁并保留工作目录和已完成结果，不得退出或结束任务；收到答复后从当前门禁自动续跑。`detection_method` 为 `rpm-owner`、`rpm-package`、`deb-owner` 或 `deb-package` 时，步骤5只确认是否迁移，不校验版本；确认后必须优先推荐目标系统仓库安装，并同时提供URL下载选项。选择系统仓库时不再确认版本和URL，无法精确匹配时使用同一目标产品的最高具体版本回填备用URL；选择URL时继续完成普通路线和安装包确认。

写入或更新 `migration-plan.json` 前，必须读取 `migration-plan-guide.md`，按其中的采集阶段字段范围、条件规则和禁止猜测要求填写。运行期业务输入仍只有 `migration-plan.json`。

## 4. 路线规划

采集阶段确认源产品到目标产品的路线。目标环境架构、权限、磁盘、网络、JDK和包管理器检查仍由
`migration-precheck` 在鲲鹏目标机执行。路线推荐、目标产品、目标版本、安装包来源和应用迁移相关SQL适配决策必须展示给用户并取得明确答复；模型不得自行完成确认。openGauss 存在多个目标 OS 构建包时，先按 `migration-route-reference.md` 的 openGauss 专属自动探测规则静默获取目标机 OS/glibc 并自动匹配唯一包（用户无感知，不让用户在构建包之间选择，也不展示 glibc 区间、依赖补装等细节），再把匹配结果作为唯一推荐展示确认；其他产品保持原有目标 OS 确认流程不变。

## 5. 制品规则

补采的真实可交付制品（应用包、配置、前端等）必须落入 `details/artifacts/` 并登记真实路径、size/SHA-256；仅 READ_TEXT/READ_MANIFEST/LIST_PATH/QUERY_PACKAGE 等证据元数据可留在 `details/internal/scan-results/`，不能把内部 metadata 路径当成可交付制品。

Java 启动事实记录在 `java-launches.tsv`，列为 `pid/component/launch_mode/entry_point/working_directory/deployment_root`；classpath 引用记录在 `java-classpath.tsv`，列为 `pid/component/deployment_root/path/role`，角色为 `dependency` 或 `middleware_library`。这些内部事实不改变业务计划 Schema，也不是交付包路径。

classpath 的 flat 多 JAR、通配符、环境变量 `CLASSPATH` 和 `--class-path=` 都是引用事实，默认不自动复制为应用包；共享 JAR 保留每个进程/部署的引用，不按引用次数重复复制。只有真实 `java -jar` 的入口 JAR 是直接启动 primary，入口后的额外 JAR 参数不能成为 primary。被 cp 引用的 JAR 即使有 `Main-Class` 也不自动变成独立候选；未运行的真实 standalone 可执行 JAR 仍可保留为待确认候选。

Tomcat、Elasticsearch 等中间件的 lib/plugins/modules/bin 库、插件和工具不作为业务应用，带 `Main-Class` 也不是独立应用证据。webapps 下真实 WAR 保留为应用；显式 `-jar` 启动的真实业务包不因位于 lib 而丢弃。

配置文件和经确认采集的应用包复制到 `details/artifacts/`，并把相对路径写入：

- 中间件、数据库：`source.artifact_paths[]`；
- Java应用：`packages[].local_path`；
- 前端资源：`frontend_resources[].local_path`。

前端资源指 Java 应用对外提供或依赖的静态资源目录（HTML/CSS/JS 等），包括 Nginx `root`/`alias` 指向的目录、Spring `web.resources.static-locations` 指定的 `file:` 目录，以及 Java 应用部署目录旁的 `static`/`public`/`dist`/`web`/`frontend`/`html`/`ui`/`portal` 等目录。采集脚本将前端资源目录打包为 `details/artifacts/frontend/<id>/<name>.tar.gz`，在 `collected-artifacts.tsv` 中记录为 `frontend` 类别，并写入 `frontend_resources[]`（`served_by` 为 `nginx` 或 `java-application`）。未检测到前端资源时不写该字段。

目标组件包规划写入组件 `packages[]`。`source_type` 仅允许 `SYSTEM_REPOSITORY`、`OFFICIAL`、`MANUAL`：系统仓库安装使用 `SYSTEM_REPOSITORY`；从明确 HTTPS 地址下载使用 `OFFICIAL`；仅当用户选择自定义版本且在镜像仓和官网均未找到对应安装包时使用 `MANUAL`。`SYSTEM_REPOSITORY` 不要求本地安装包，但仍要填写 `download_url` 作为备用来源；无法精确匹配时使用同一目标产品的最高具体版本。`OFFICIAL` 必须给出 `download_url`，`MANUAL` 必须给出预期 `local_path`。目标环境无网络时的下载和上传提示由目标检查阶段处理，本 Skill 不因此默认使用 `MANUAL`。

迁移辅助工具包统一声明在 `target_environment.migration_tools[]`，每个条目保存工具包标识、名称、版本、类型、文件名、下载地址、本地路径、`status` 和 `tools[]`。`type` 仅允许 `ARCHIVE` 或 `FILE`。`tools[]` 的每一项只填写 `name`，用于提示模型从哪个工具包获取工具；运行入口、路径、依赖关系和运行参数不进入计划。目标预检将本地工具包复制、下载工具包保存到 `tools/packages`；仅 `ARCHIVE` 类型展开到 `tools/unpacked`，`FILE` 类型直接使用工作副本。`migration_tools[]` 中出现的每个工具包均为执行必需项，目标预检全部准备并校验，不再根据 `route` 按需跳过。工具包 `status` 只允许 `PENDING_DOWNLOAD/PENDING_UPLOAD/URL_REQUIRED/READY`。运行入口只从统一 `tools` 目录解析。采集报告保留完整证据和排除项，主计划只保存后续执行需要的信息。

## 6. Java应用与SQL

先结合启动入口、部署根目录、启动脚本和元数据确认包的应用归属，再取得用户明确确认。一个应用可以有多个 `packages[]`，不得按 cp/dependencies/artifact 拆成多个应用；cp 内的应用组件、重复/共享依赖、中间件插件须分别核实角色，不能将全部引用自动当作应用组件。主类（mainclass）启动而 owner/部署归属缺失时保持 unknown/待确认，受限补采部署证据并让用户确认归属；没有真实交付包时不得编造 `packages[].local_path` 或生成可执行应用计划。

每个纳入系统迁移的Java应用都必须采集实际运行或交付使用的JAR/WAR组件并写入 `packages[]`；至少包含一个JAR/WAR组件，且 `packages[].local_path` 不允许为空。`install_location` 记录源端应用安装/部署位置，仅作为部署上下文参考；`packages[].local_path` 记录JAR/WAR组件在采集交付中的实际存放地址，Java应用迁移只通过该字段定位输入组件。
系统迁移直接基于采集到的JAR/WAR组件执行应用迁移，不采集源码目录。Java应用若存在对外提供的前端静态资源（HTML/CSS/JS 等），随应用一并采集：应用以 Nginx 转发静态资源时按 §5 采集 Nginx `root`/`alias` 目录；应用内嵌或外置静态目录时采集 Spring `web.resources.static-locations` 指定的 `file:` 目录及部署目录旁的前端目录，写入 `frontend_resources[]`。数据库产品发生变化或SQL方言需要适配时，将
`application_sql_migration.requires_sql_adaptation` 设为 `true`，并记录 `selected_route`。

## 7. 打包要求

`package.sh` 校验原有七个报告标题、架构摘要、制品索引和计划内真实路径。存在 `scan-results/discovery` 时先调用 Agent 端 `discovery.py validate --final`；缺口未接受、候选未处理或范围未真实确认不能交付。无 discovery 时保持旧采集包兼容。

Agent 仅根据 overview、批次与 evidence 限量输出编写现有报告原七节基础内容和架构 components/relations，不读取全量 state/JSONL、不手动复制全量候选或计算 hash。`collection-report.md` 是**采集汇总报告**，只保留七节基础内容（至第 70 行结束）；禁止将第 70 行之后的内容（发现候选明细表、排除项全量表、扫描缺口等 DISCOVERY 自动区域）写入报告，候选、排除、unknown/unsupported、缺口与真实确认等明细仅保留在 `details/devkit-source-scan-details.tar.gz` 归档与内部持久状态中。基础内容和真实确认准备好后调用 `python3 scripts/discovery.py render --run-dir <RUN_DIR>`，由 CLI 确定性保留原七节与 components/relations，仅刷新 discovery 结构、报告自动区域和指纹。然后执行 `validate --final`、远程 cleanup 和 package。render 不是识别器，也不能代用户确认。

以下结构映射和指纹规则仅供 render/package 实现与校验，**不要求模型读取全量状态或手工执行**：架构新增 `discovery`，其 `candidates` 全量列出当前 candidate_id/revision 及判定、理由和证据，`excluded_candidates` 按 candidates 顺序列 `{candidate_id,revision,reason,evidence_refs}`。`scan_gaps` 原样复制 state.coverage_gaps，`gap_acceptance` 原样复制 state.gap_acceptance（无接受为 null），`user_confirmations` 原样复制 state.confirmations（无确认为空对象），架构 `budget` 原样映射 state.build_budget；不能只列标题或重新概括而漏项。`state_ref` 固定 `scan-results/discovery/`。包脚本检查架构候选集合与持久状态相符，并逐字段比对 `analysis/state.json` 的当前 analyses；渲染时 revision 类型和产品/版本 unknown 值必须原样保留。关系必须附证据；没有证据不生成关系。报告在原强制标题下包含“全部发现候选”“排除项与依据”“扫描缺口与用户确认”，记录补采预算与轮数、unknown/unsupported 和真实范围结论。

架构 `generation` 复制 state.generation；架构 `state_sha256` 与报告独立一行 `discovery-state-sha256: <指纹>` 使用同一指纹。render 取 state 的 `generation/candidates/analyses/coverage_gaps/gap_acceptance/confirmations/build_budget` 七个键（缺少为 null），用 `json.dumps(projection, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')` 计算 SHA-256。指纹用于报告过期门禁，不替代证据/真实确认校验。

源端必须保留到最后补采与同步结束。最后同步后 build/识别/确认并通过 final 校验再 cleanup；cleanup 自身再次同步并校验，失败不删除源端证据。cleanup 最后 build 后调用 `package.sh --run-dir <RUN_DIR> --validate-discovery-only`（完整校验 discovery/报告/架构、计划 collector 契约、计划制品路径、全部已采制品存在性及 size/SHA-256 后才退出；无打包/业务回写），任何 revision、确认、缺口或报告指纹变化导致过期都返回并保留源端，重做识别/确认后调用 render、validate 再重试，不能自动刷新掩盖范围变化；清理失败不能忽略后打包。打包生成 `details/devkit-source-scan-details.tar.gz`（包含完整 discovery 持久状态和证据），回写源端交接路径，再进行 `collector-final` 校验；业务迁移计划 Schema 不变。
