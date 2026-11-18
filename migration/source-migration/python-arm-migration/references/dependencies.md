# 阶段 3：依赖入口与 wheel 准备

## 1. 确定本次有效依赖输入

1. 沿用 [主流程](workflow.md) 和 [工作目录约定](../SKILL.md#4-工作目录约定) 的 `PROJECT_ROOT / WORK_DIR / target_python`；本页依赖声明取自已经检查的源码副本。从扫描入口列表、部署说明和实际功能确认依赖入口、extras 与目标 marker；不合并无关测试/示例的 requirements。
2. 按下表选择处理方式。原项目声明与 lock 只读；派生输入写到任务目录，并记录来源及选择。

| 情况 | 处理 |
|---|---|
| 已明确的 requirements | 设 `deps_file="$PROJECT_ROOT/requirements.txt"`，保留声明与约束 |
| 根 pyproject 的静态 PEP 621 | 用下方 `export-deps` 导出运行依赖及指定 extras，保留 marker |
| lock 是本次权威输入 | 使用该生态已安装、获准工具的导出方式，核对版本、marker、extras 和目标兼容性；不能用松散声明替代 lock |
| setup.py、Poetry/Pipfile 特有语义或动态元数据 | 只读调查，取得保持原约束的可信导出；需要执行元数据钩子时，先按第 8 节审阅并确认具体执行 |
| 未找到声明或多入口无法确定 | 记录缺失材料并调查，不认定为零依赖 |

```bash
ai-migration python-arm-migration export-deps --project "$PROJECT_ROOT" \
  --output-dir "$WORK_DIR/reports/dependency-input"
deps_file="$WORK_DIR/reports/dependency-input/requirements.txt"
```

3. 需要 extras 时按已确认的组名追加 `--extra`，多个组重复指定。工具只导出静态 `project.dependencies` 和所选组，不求解、不证明 lock 一致、不加入 `build-system.requires`。动态依赖、未知组、直接 URL 或依赖 `extra` 上下文的 marker 会拒绝导出，转为专项调查。
4. 调用 pip 前，Agent 读取**全部生效的 `-r/-c` 闭包**，检查文件路径与声明。只接受项目内明确的声明/约束；拒绝未获准的 URL/VCS/本地包、editable、索引覆盖、额外 find-links 和可执行配置。不要把任意原始文本直接交给 pip；`--no-index` 也不能拦截声明中的直接 URL。
   可用 `inspect --requirements <已选入口>` 取得闭包索引；多个入口重复传参。PARSED 只表示支持的声明已静态读取，不能证明来源已批准、marker 图已满足或哈希与下载包相符。Poetry/Pipfile/其他 lock 的语义继续使用原生态获准工具导出，保留原锁和指纹。
5. lock 与声明同时存在时解释二者关系，保留原约束。先找原约束内 ARM64 wheel；不可得时调查同版本可信 sdist，按第 8 节构建。改变明确固定版本或锁约束需另行确认。

## 2. 准备同一目标解释器的任务 venv

先确认声明/锁及源码实际使用的依赖 API，获取候选元数据并解析约束；缺少必要源码元数据时审阅后生成，选定候选形成可安装制品后检查 wheel，再安装和最小依赖/API检查。现代 pip 优先以 --dry-run --ignore-installed --report 提前集中发现已能由元数据证明的冲突；不能保证一轮发现全部问题。sdist 的 dry-run 也可能执行后端，仍须先审阅/授权。

按[目标解释器](target-interpreters.md)创建正式、试装及构建环境，设置 pip_python 和 target_flags。保留目标版本，不要求旧版 pip 支持现代参数。所有下载/构建使用任务 build/tmp、build/pip-cache 和独立日志；检查 pip 配置及实际来源。venv 不是代码隔离设施。

## 3. 路径 A：使用已有 wheelhouse

1. 确认来源与文件目录已获准。现有仓库可能有不同平台/版本，先根据依赖与目标标签选出本次候选，复制到任务内新的 wheel-only 目录；候选应足以覆盖传递依赖。
2. 候选优先按元数据收敛；不把所有版本同时混入最终安装目录。设 `wheelhouse="$WORK_DIR/downloads/wheelhouse"`，并执行第 5 节检查。已有外部 wheelhouse 保持只读，候选复制到本任务后检查；候选中的不兼容文件可以保留为调查材料，但不能混入最后安装集合。
3. 不隐式联网补包。缺 wheel 时查明具体包、版本/ABI、拟用索引和实际文件来源，按[安装确认](component-installation.md#3-准备方案并集中确认)沿用授权或提问，确认后由 Agent 转路径 B 下载；只有被拒绝/暂缓、无兼容制品或实际条件不满足时保留具体缺口。

## 4. 路径 B：从已获准来源下载 wheel

1. **前提**：来源索引及实际文件域名已由本次或已有授权覆盖，入口闭包已检查。示例中的 PyPI 地址只是参数示例，不代表默认授权；私有索引按实际场景使用。
   尚无来源授权时，先查询符合原约束的候选并提出实际下载/安装方案；用户确认后继续下面的命令，不仅报告“未授权”并结束。确认用于授权哪些网络访问、安装和可能的系统变更，必须在问题中说明。
2. 新建空目录，使用目标 pip 下载完整图，只接受预编译 wheel：

```bash
wheelhouse="$WORK_DIR/downloads/wheelhouse"
mkdir -m 700 -- "$wheelhouse"
index_url=https://pypi.org/simple/
"$pip_python" "${target_flags[@]}" -m pip --isolated --disable-pip-version-check \
  --cache-dir "$WORK_DIR/build/pip-cache" download \
  --only-binary=:all: --index-url "$index_url" \
  --dest "$wheelhouse" -r "$deps_file" \
  > "$WORK_DIR/logs/download_1.log" 2>&1
```

3. 记录真实退出码，核对日志中的实际来源、版本与 marker。解析报告只作证据，不当成可直接安装的 lock；保存本次候选选择、哈希和派生约束，后续下载/构建/安装使用同一选择。只在获准域名范围内访问网络；镜像重定向、传递依赖直接来源或其他来源不明确时停止该分支，调查后继续。不扩大网络授权、不改版本解冲突。
4. 失败时保留候选和日志，区分网络、认证、约束冲突与无兼容制品；在已有授权内处理可修复项，新增可信来源按具体方案确认后继续。“本次源未找到兼容 wheel”不等于全网没有；不擅自改变固定版本；同版本源码候选转第 8 节。下载成功后完成第 5 节，并在检查与授权满足后由 Agent 继续实际安装，不能仅交付下载文件。

### 4.5 下载源超时与镜像回退

`files.pythonhosted.org`（PyPI 默认文件域名）偶发 0 字节/连接超时，属网络层瞬断而非约束或制品问题。在已获准来源范围内，可改用等价镜像作为下载源继续本轮（新日志轮次 `download_2.log`），例如阿里云 PyPI 镜像：

```bash
index_url=https://mirrors.aliyun.com/pypi/simple/
"$pip_python" "${target_flags[@]}" -m pip --isolated --disable-pip-version-check \
  --cache-dir "$WORK_DIR/build/pip-cache" download \
  --only-binary=:all: --index-url "$index_url" \
  --dest "$wheelhouse" -r "$deps_file" \
  > "$WORK_DIR/logs/download_2.log" 2>&1
```

镜像与官方索引是**不同来源域名**，等同于一次来源授权变更：首次使用前需集中确认该域名在本任务获准范围内。下载后仍按第 5 节执行 wheel 检查并核对 SHA256——镜像只是传输通道，不改变制品指纹或来源核验要求。若镜像把请求重定向到授权范围之外的其他域名，即停止该分支并调查，不扩大网络授权。镜像瞬断同样最多重试 2 次，不靠减少取证消除下载时间问题。

## 5. 检查 wheel 并离线确认依赖图

1. 对**本次选定目录**执行 wheel 检查，使用当前目标解释器和主机的兼容标签：

```bash
ai-migration python-arm-migration inspect-wheels --wheelhouse "$wheelhouse" \
  --target-python "$target_python" --cache-dir "$WORK_DIR/build/inspection-cache" \
  --output-dir "$WORK_DIR/reports/wheel-inspection"
```

2. 读取 `wheel-report.json` 的逐 wheel 结果。检查涵盖文件名与 WHEEL 头标签一致性、格式版本、Python 要求、Name/Version 元数据、归档路径、启动文件、原生文件头和直接依赖来源。启动文件包括 `.pth / .start`、`sitecustomize / usercustomize` 的源码、字节码和原生扩展形式；发现后保留 REPORT 并调查，不直接安装。损坏或结构不合法的 wheel 在 `issues` 中给出具体问题码。`COMPATIBLE_CANDIDATE` 表示候选检查通过；Agent 仍需确认来源，并通过下一步解析完整依赖图。
   检查还包含整包 SHA256、RECORD 的清单/大小/内容哈希、安装路径归一化及 `.data` 搬移碰撞、SOABI/文件名/实际架构交叉核对与适用的 ELF 系统要求。SHA256 是指纹，只有与可信预期值比较才证明来源完整性。Requires-External 原样作为待复核线索，不自动安装系统包。纯 Python/abi3 标签不免除版本、内容及依赖检查；any wheel 含原生文件保留 REPORT。
3. 只对技术检查满足、复核事项已闭环、来源明确且符合约束的候选离线解析，具体按[复核提示与安装判定](#10-复核提示与安装判定)。下例仅用于支持 --dry-run/--report 的目标 pip；旧版按[离线试装](target-interpreters.md#3-旧版-pip-的离线试装)，不得照抄现代参数：

```bash
"$pip_python" "${target_flags[@]}" -m pip --isolated --disable-pip-version-check \
  --cache-dir "$WORK_DIR/build/pip-cache" install \
  --dry-run --ignore-installed --no-index --find-links "$wheelhouse" \
  --only-binary=:all: --report "$WORK_DIR/reports/dependency-resolution.json" \
  -r "$deps_file" > "$WORK_DIR/logs/dependency-resolution_1.log" 2>&1
```

4. 核对退出码与 report：全部生效的直接/传递依赖、extras、版本与目标 marker 都应得到满足，实际来源应为已检查的本地候选。保存 pip 原始报告；后续安装使用原声明与约束，安装报告本身不能代替 lock 或安装输入，见 [pip 安装报告](https://pip.pypa.io/en/stable/reference/installation-report/)。
5. **产物交接**：在 `$WORK_DIR/progress.md` 记录 `deps_file / wheelhouse / pip_python`、来源、选择及解析结论。实际安装继续使用相同声明/约束与稳定的本地候选；输入一旦变化，重新检查和解析。重跑时报告、阶段输出目录和日志都另取新名称，日志轮次递增为 `_2`、`_3`。安装方式见 [构建关卡](build-and-safety.md#2-五个构建关卡)。

6. **未固定版本回溯耗时**：当某依赖未固定版本（如 `cryptography`）且 pip 在大量已发布版本间回溯求解时，下载/解析可能明显变慢甚至接近超时。这是 pip 正常的解析行为，不是错误或来源问题，不要靠改版本范围来“修复”。按下列任一方式收敛，均不改原始声明：
   - 先对已确认的候选用 `--no-deps` 单独下载/安装，缩小本轮待解集合，再分轮补齐传递依赖；
   - 生成本次 `constraints.txt`，用 `-c constraints.txt` 把本次选定的版本固定下来再求解完整图；
   - 或按原声明允许范围选定一个具体版本直接固定为本次候选。
   无论哪种方式，记录实际选定的版本与选定依据（来源、约束、目标标签）。固定版本属于本次派生输入变更，若其偏离了原项目的明确固定版本或锁约束，仍按 §2 规则 5 集中确认。回溯本身不产生来源授权变化，下载源超时另按 [§4.5](#45-下载源超时与镜像回退) 处理。

## 6. 路径 C：明确零依赖

1. 只有明确的空声明，或已确认所选 extras/目标 marker 下无生效依赖，才能采用此路径。没有声明、解析失败、未处理动态元数据不能证明零依赖。
2. 保存空声明依据或 pip 成功解析后 `install=[]` 的报告，确认没有未处理 lock 或入口。没有生效依赖时无需 wheelhouse、wheel 检查或依赖安装；安装和 pip_check 记为 NOT_APPLICABLE。
3. 零运行依赖不代表零构建依赖；打包另按 [打包分支](build-and-safety.md#24-package_build适用打包) 判断。继续语法与原生检查。

## 7. 原生动态库线索复核

1. DevKit 的 `.so` 清单来自 ctypes 字面量加载表达式和目标 OS 字典，分别于 Python 包依赖处理。读取源码项和 `native_libraries`，保留每个调用位置；变量/f-string 没有库条目时仍要追踪，不将其当成无依赖。
2. 按调用链、启用配置与部署布局，确认库用于构建、运行或可选功能。必需性未确认时记录 UNKNOWN；同 basename 的不同实际路径或构件不能合并为同一兼容结论。
3. 在目标主机只读定位候选库，解析实际链接目标，检查可用文件、版本来源和 ELF 架构；使用已安装的只读工具调查 ABI/符号需求。不导入项目、不调用 ctypes 加载库、不执行未知二进制，也不把系统库目录当项目递归扫描。
4. 字典 level 0/1 不能证明实际二进制兼容，level 1 不能授权第三方源码编译；level 2/3 也不直接证明项目不可迁移。URL 是来源线索，不能由字典等级直接安装 RPM 或替换库；确认缺失对象、兼容版本和可信来源后，按[组件获取与安装](component-installation.md)提出具体制品/系统库方案，用户批准后由 Agent 实际安装并复核，不突破版本约束。
5. 在 progress.md 的原生问题记录或必要的独立明细中记录调用位置/表达式、库名、字典等级、实际候选路径、架构、版本/ABI 证据、构建必要性、已知事实与未知项。无法定位或无法证明的部分保持未解决，交给计划和最终报告。
6. 已确认缺少构建必需库时，先按具体安装方案补齐可解决对象并复核；仍缺失、不兼容或必要性未明且可能影响构建时，保留 PARTIAL/BLOCKED 及原因。已确认仅影响运行的事项记录实际未验证的运行条件，不伪装为运行验证通过；无条件安装或改代码都不能由字典等级触发。

## 8. 同版本 sdist 与构建结果复用

1. 先查询已获准索引/上游的机器可读元数据，记录原声明、候选版本、Requires-Python、文件 URL 和可信预期哈希。任务内缓存查询与候选，不反复搜索同一对象。未锁定依赖按原范围选择；改变固定版本或锁定需确认。
2. sdist 按已核验的直接制品 URL 静态下载，核对来源/哈希/大小；先列归档目录，拒绝绝对/越界路径、链接、碰撞及异常规模，再隔离解包到 build/。检查 PKG-INFO、pyproject.toml、setup.py、构建脚本、外部下载、编译参数及构建依赖。`pip download --no-binary` 可能执行元数据钩子，不能用来绕过审阅。
3. Agent 准备具体包/版本/源码哈希、实际来源、构建入口、工具/头文件/传递构建依赖、任务目录、权限和命令。已有授权覆盖时执行；否则将已知对象集中确认。普通下载授权不自动覆盖源码执行，新增来源或未覆盖构建对象补充确认。
4. 审阅并获准后，先准备构建依赖，再以本次执行账号（默认 root）在任务内独立环境和获准的无网络隔离条件下构建。venv/--no-build-isolation 不等于隔离网络；使用可用隔离设施并保存证据，缺设施时提出具体环境方案。动态元数据也属于该执行范围；必要导入先追踪初始化副作用，不另行启动业务。
5. 例如已审阅、支持 pip wheel 的具体源码目录可用目标兼容 flags 运行 `pip --isolated wheel --no-deps --no-index --no-build-isolation --wheel-dir <本轮wheel输出> <已审阅源码目录>`；后端/legacy 参数由 Agent 按实际配置选择，不执行未知后端碰运气。构建输出与运行候选分开，产出必须再 inspect-wheels，并核对名称、版本、RECORD、ABI、原生架构、系统要求和资源，再进入完整图解析与安装。
   **避免 egg-info 污染源码树**：直接对 `PROJECT_ROOT` 运行 `pip wheel` 会在源码树里生成 `<pkg>.egg-info/`，随后被 `inspect`/`copy-project` 扫描进清单、污染证据。构建前先把源码复制到任务 build 目录再对其 `pip wheel`；若已在源码树生成，构建后执行 `find "$PROJECT_ROOT" -name '*.egg-info' -exec rm -rf {} +` 清理，并复查清单不再包含该目录。CLI 侧 `collect_tree` 已排除 `*.egg-info`（归入 `excluded_summary.build_artifact_dirs`）作为防御纵深，但 Agent 仍应在构建后清理以保持源码副本干净。
6. 在过程记录登记每个构建的源码/构建依赖哈希、目标环境/ABI、工具链版本、实际命令/参数、隔离方式、退出码、日志和产物 SHA256。复用仅限任务内且以上依据一致、产物哈希仍匹配的结果；源、目标、参数、依赖或工具链变化即重验/重建，不直接复用安装成功结论。
7. 同因失败没有新依据时停止该项，继续独立工作；有明确修复方案才新开轮次。网络瞬断最多重试 2 次；下载时间不能靠减少取证来消除。实际查过的来源无候选时准确记录范围，不推断全网没有支持。

## 9. 依赖收敛、检查复用与最小探针

1. 工具环境复用现有匹配安装；目标兼容的解析环境只装必要 pip/工具，现代解析不先安装整套运行依赖。旧 pip 仍走兼容试装。候选收敛后再完成必要构建和项目依赖安装；动态元数据必须先执行后端时，完成具体审阅/授权后补齐该动作，不绕过审查。
2. API 预查先结合项目导入/调用与候选文档或静态文件；候选没有可安装制品时不能先导入。发现新约束/API问题可回到候选选择，仅处理受影响部分，不擅自升级 Flask/JWT 等固定版本来让安装成功。
3. 缺 wheel 的 sdist 先放在单独目录，执行 `inspect-sdists --sdist-dir <本次候选目录> --source-hints --output-dir <新的报告目录>`，再 summarize 其 sdist-report.json。静态报告包含指纹、元数据声明、构建入口/钩子行号、原生成员和未知项，不解包执行。可选 source-hints 额外读取归档内源码的导入/符号、架构、构建工具和资源引用线索，给出成员/行号；单文件最多 1 MiB、额外源码总量 8 MiB，完整文件清单、未读原因与截断状态保留。它是文本线索索引，注释/字符串也可能命中，不证明执行语义或 API 兼容。UNKNOWN/空字段不证明零依赖，COMPLETE 不证明源码可执行。按索引查看必要执行链，不一次打印多个包完整 setup.py/PKG-INFO；摘要不代替代码审阅。
4. inspect-wheels 的 --cache-dir 使用任务 build/inspection-cache；不得与输入 wheelhouse、报告目录重叠。哈希、文件名、目标 ABI/libc、检查器代码及相关工具身份一致时复用静态结果，每轮报告仍完整列出候选、命中与证据；工具失败/不完整检查不缓存。缓存不是安装/API/使用场景结论，执行源码时不要开放检查缓存的写权限。wheel-cache.json 单独记录实际存储结果，失效或损坏后重新检查。
5. 候选检查通过且已获准安装后，在目标解释器任务环境进行最小依赖检查，方法见[第 11 节](#11-最小依赖与-api-检查)。它与元数据、pip check 分项记录。失败只影响相关项，版本/锁变更仍集中确认。
6. 安装集合与确认图一致、检查通过且没有失败残留/无关构建工具的候选环境，可原地登记为最终运行环境；不为改名再次安装、不搬移或复制 venv。环境被失败安装污染、残留不能解释或目标 ABI 改变时才重建；记录实际解释器路径、图/制品指纹及检查证据。后续变化只重做受影响部分，最终语法与产物复查保留。

7. 昂贵构建前集中核对候选源码中的目标架构分支、项目实际所用 API 与 Python/Cython/NumPy 等工具约束，登记于 reports/build-preflight.json。用具体导入/调用和候选版本的源码/官方说明核验，不按包名套黑名单，不承诺一次静态检查发现全部问题；固定版本或锁变更仍集中确认。必要动态元数据和构建按获准路线执行，安装后最小探针不能省略。长源码构建采用 [build-job](long-builds.md)，不使用短探针超时或反复轮询。

## 10. 复核提示与安装判定

1. 原始 wheel-report 的 REPORT/issues 是扫描事实，不直接等于 Agent 的安装决定。架构、ABI、标签、RECORD/哈希、归档结构、安装路径碰撞、版本或必需系统要求的实际失败必须解决后重新检查；缺少必要证据不能按“人工已看过”放行。
2. 启动文件、Requires-External、直接来源等复核提示由 Agent 调查实际内容、引用、目标库和来源。只有逐项证明适用条件满足、实际执行行为已审阅且授权覆盖后，才能登记为已解决并继续；尚未确认的项保持未解决。直接来源必须落实为已检查的本地安装输入，不能仅靠 --no-index 假定不会联网。
3. 闭环记录至少绑定 wheel 文件名/SHA256、问题码、目标环境证据、适用性、调查结果、授权和验证。保留原始 JSON、退出码和缓存状态，不把 REPORT 改成伪造的通过；对实际改变过的制品重新扫描。环境、制品或使用条件变化时重新复核对应项。

## 11. 最小依赖与 API 检查

本检查允许在目标环境导入已审阅的选定依赖，确认项目实际需要的模块、公开符号或最小接口前提。它不启动项目、服务、浏览器、数据库或业务测试，不自动导入整个项目。

1. 先从项目导入/调用点明确待查模块/符号和预期，记录关联文件行号；确认候选已安装、来源/版本/哈希及启动文件已经审阅，明确探针代码。没有可安装制品时先做静态/元数据调查，不能先导入不存在的候选。
2. 使用本次目标环境的解释器、独立子进程与任务 build/probes/ 内新建空工作目录；清理 PYTHONPATH 和业务配置，HOME/临时文件位于任务内。Python 3 用 -I，2.7 用 -E -s，不使用 -S 隐藏已审阅的依赖安装。沿用已审阅隔离方案：系统/工具/依赖目录只读、限定探针临时写入、关闭网络；不要把原项目目录加入 sys.path。
3. 例如已审阅的具体检查可为 `from flask_jwt_extended import JWTManager, jwt_required` 或 `from lxml.html.clean import Cleaner`。根据项目实际所用接口选择，不能因为示例存在就无条件检查或升级这些包。一般只导入并核对符号；需要最小调用时先确认没有外部副作用，记录参数和期望。
4. 每个探针默认最多 60 秒，使用宿主可终止进程组的执行方式并保存完整日志；输出用 summarize 查询。耗时合理但超过默认值时根据包特性明确调整，不把超时直接等同 API 不兼容。进程、超时、导入/符号错误分别记录，禁止无界等待和反复执行同一失败。
5. 证据记录选定环境、安装图/制品指纹、探针代码/命令、模块/接口、预期、退出码、日志及对应源码位置。分别描述元数据关系、安装、API 探针的真实结果；通过只证明本次检查过的接口前提，不推断业务行为。
6. 依赖、相关闭包、目标解释器或系统库变化后重做受影响探针。固定版本不满足时先调查当前版本的适配方式，需要改变明确约束/锁则集中确认。过程记录只留决定和证据，避免重写长篇调查。
