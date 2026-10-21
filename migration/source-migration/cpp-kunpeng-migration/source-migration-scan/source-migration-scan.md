# 阶段 4：源码迁移扫描与适配

阶段 3 已完成用户确认和依赖切换后，先运行 DevKit 扫描，再按报告修改源码和构建配置。扫描完成前不修改源码或构建配置；Automake 项目可先按原构建方式运行 configure 生成 Makefile。

输入为 `PROJECT_ROOT`、`WORK_DIR`、`SKILL_DIR`，路径约定沿用主 Skill。正常执行按本文调用即可；参数不明确时先查看对应子命令的 `--help`，失败时先看错误摘要和日志。只有怀疑脚本实现有误时，才查看对应源码。

## 4.1 运行 DevKit 扫描

### 4.1.1 定位并验证工具

~~~bash
python3 "$SKILL_DIR/source-migration-scan/scripts/ai_migration_tool.py" ensure --work-dir "$WORK_DIR"
~~~

脚本依次检查用户指定目录、`AI_MIGRATION_DIR`、工作目录中的工具包，未找到时按默认直链下载；校验 Linux aarch64 主机、aarch64 ELF 及 `porting src-mig --help`。成功返回一行 JSON：

~~~json
{"execution_status":"ready","source":"work_dir","version":"26.2.T5","ai_migration_dir":"/path/to/tool","binary":"/path/to/tool/ai-migration","path_file":"/path/to/work/reports/ai_migration_path.txt"}
~~~

路径写入 `reports/ai_migration_path.txt`，后续通过 `scan` / `run` 调用，无需重新查找工具。用户已提供目录或安装包时，分别追加 `--tool-dir <目录>` 或 `--archive <tar.gz>`。

退出码为 0 后进入扫描；参数错误（2）先修正参数，工具查找、下载或校验失败（3～6）向用户确认「重试或手动下载」「中止」，已有工具包目录通过 Other/其他的自定义输入提供，不带着无效工具进入适配。参数默认值、失败字段和处理方法见 [工具调用与排障](#45-工具调用与排障)。

### 4.1.2 执行扫描

~~~bash
python3 "$SKILL_DIR/source-migration-scan/scripts/ai_migration_tool.py" scan \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR"
~~~

构建类型默认读取当前工程已完成的阶段 1 报告，也可显式传 `--build-system`：

| 工程类型 | 参数值 |
| --- | --- |
| Bazel / CMake / Make / Blade | `bazel` / `cmake` / `make` / `blade` |
| Automake | `make`，扫描前先生成 Makefile |
| SCons / 其他 | `scons` 或 `other`，扫描时映射为 `other` |

扫描默认使用一半 CPU 线程（至少 1），可用 `--threads <N>` 覆盖；`--scan-timeout <秒>` 默认不限制。脚本完成扫描和汇总，报告输出到新的 `reports/devkit-<时间戳>/`，并校验本轮摘要文件，不把旧摘要当成本轮结果。

成功 JSON 包含 `status=completed`、`build_system`、`build_flag`、`threads`、`report_dir`、`scan_log`、`summary_log`、`scan_returncode`、`summary_returncode`、`summary_txt`、`summary_json`。保留 `report_dir` 为 `DEVKIT_REPORT_DIR`，供本阶段和阶段 5 使用。

| 退出码 | 处理 |
| --- | --- |
| 0 | 扫描和汇总成功，读取摘要 |
| 2 | 修正参数；构建类型不明时补充环境检查或显式指定类型 |
| 7 | 扫描失败，查看 `scan_returncode`、`log_tail` 和 `scan_log` |
| 8 | 汇总失败或摘要无效，查看 `error`、`summary_returncode` 和 `summary_log` |
| 125 | 工具未就绪，重新执行 ensure |
| 1 | 其他执行错误，查看 `error` |

失败输出只包含当时可用的字段，不假定已有成功结果中的全部路径。详细失败形态、单独重跑汇总的方法见 [工具调用与排障](#45-工具调用与排障)。

### 4.1.3 读取报告摘要

~~~bash
python3 "$SKILL_DIR/source-migration-scan/scripts/ai_migration_tool.py" run --work-dir "$WORK_DIR" -- \
  source-migration read-summary all --work-dir "$WORK_DIR"
~~~

`all` 输出 Rule 类别、各类别统计及 Rule 明细样例。后续可只查询 `rule_categories`、`categories`、`rule_detail_sample`，或用 `has_rule` / `has <CATEGORY>` 判断条件；11 表示没有 Rule，12 表示没有指定类别，不视为执行故障。

样例用于定位，不能代表完整问题清单。按类别、文件和行号查询对应报告明细，处理全部 Rule；Suggestion 结合实际采用。需要补充信息时读取对应明细及相关函数、条件编译分支，避免反复读取整份报告或无关源码。

## 4.2 源码与构建适配

### 4.2.1 确定替代方案

读取 `$WORK_DIR/reports/user_decisions.txt`，仅为报告涉及的 AVX/SSE 或 MKL 问题确定策略：

| 用户已确认的方案 | 策略 | 执行内容 |
| --- | --- | --- |
| 鲲鹏加速库 KSL | `AVX_STRATEGY=ksl` | 报告有 INTRINSICS / INTRINSICS_LIBRARY Rule 时安装 KSL，使用 avx2ki 兼容层并添加链接选项 |
| NEON 替代 | `AVX_STRATEGY=neon` | 使用 NEON 等价实现，不安装或链接 avx2ki |
| 禁用 AVX 优化 | `AVX_STRATEGY=disable` | 仅禁用已确认的可选优化，保留核心功能与 x86 实现 |
| KML / OpenBLAS / 禁用 MKL 模块 | `MKL_STRATEGY=kml/openblas/disable` | 按确认方案替换库或禁用对应模块 |

遇到相关问题但缺少决策时，再向用户补充确认。未涉及 AVX/MKL 的工程不需要选择这两项。

### 4.2.2 按问题读取对应说明

先按 [构建选项](references/build-system-flags.md) 中对应构建系统的章节核对 aarch64 配置，移除或隔离不支持的 x86 选项，并按所选方案配置头文件与链接路径；已有配置正确时不修改，建议选项酌情采用。此步骤不依赖扫描报告是否出现 COMPILER_OPTION。

其他适配说明按本次命中的问题读取；以实际问题和用户决策为准应用案例，保留原 x86 路径。构建配置使用架构条件隔离。

| 报告问题 / 条件 | 处理要点 | 按需参考 |
| --- | --- | --- |
| COMPILER_OPTION、不支持的 x86 编译参数 | 从 aarch64 配置中移除或替换；建议选项酌情采用 | [构建选项](references/build-system-flags.md) |
| ATTRIBUTE：x86 专属头文件 | 用架构宏保护；ARM 侧按策略选用头文件 | [头文件适配](references/x86-header-migration.md) |
| INTRINSICS / INTRINSICS_LIBRARY | 按策略使用兼容层、NEON 或等价实现；ksl 策略先完成安装 | [Intrinsics 适配与准备](references/intrinsics-migration.md) |
| BUILTIN_ASSEMBLES | 保留 x86 汇编，ARM 侧提供等价指令或跨平台实现 | [内联汇编](references/inline-asm-migration.md) |
| INVALID_CATEGORY 且确为 MKL API | 按已确认方案切换 KML / OpenBLAS，核对专有扩展 API | [MKL 适配](references/mkl-migration.md) |
| COMPILER_BUILTIN | 改写 x86 专属 builtin，使用架构条件或等价实现 | 对应报告建议和调用位置 |
| PRECOMPILED_MACRO | 根据代码功能补充 aarch64 分支 | 对应条件编译区域 |
| type size / 字节序 | 核对实际宽度与格式约定，必要时使用固定宽度类型及 htonl/ntohl 等接口 | 对应数据结构及读写逻辑 |
| memory align | 核对分配和加载要求，使用适合的对齐分配或非对齐访问实现 | 对应分配与访问位置 |

同一文件的相关条目集中处理。先查看命中位置及必要上下文，确认相邻分支、调用关系后再修改；不要仅按函数名机械替换。适配过程中可按需执行局部编译或运行验证，阶段 5 仍按既定范围完成整体构建验证，局部通过不代替整体通过。

## 4.3 修改完整性验证

1. 对照报告核对每条 Rule 的处理结果；Suggestion 记录采用或保留原因。
2. 在工程源码范围搜索 x86 头文件和 intrinsics，不限于已修改文件；结合所在的条件编译区域判断是否遗漏。保留在 x86 分支中的匹配是正常结果；不能用单行 grep 过滤来证明有无架构保护。
3. 检查类型大小、字节序和对齐问题涉及的实际代码，保留原 x86 行为；核对新增头文件、构建选项与所选库一致。
4. 将修改文件、要点与未解决项记入 `$WORK_DIR/reports/source_changes.txt`，Git 工程可用 `git -C "$PROJECT_ROOT" diff --stat` 辅助汇总，并补充新增文件。已有未提交改动不计为本次修改。

## 4.4 修改完成检查清单

- [ ] 本轮扫描与汇总成功，报告路径已保留。
- [ ] 命中的 Rule 已处理；需要 AVX/MKL 方案时按用户决策执行。
- [ ] KSL / NEON 的准备、头文件及链接选项与选定方案一致，无关工程跳过。
- [ ] x86 实现已保留，aarch64 构建不再使用不支持的 x86 选项。
- [ ] 已检查报告条目和相关条件编译区域，修改清单已记录。

完成后进入阶段 5，交接报告路径、改动要点及既定构建目标/配置（包括原定 tests/tools/benchmark 的启用情况）。不为减少耗时自行缩小验证范围；阶段 4 已执行的编译或测试一并交接命令、范围和日志，阶段 5 核对后复用。尚未执行或改动后已失效的验证仍需完成。

## 4.5 工具调用与排障

正常流程按 4.1 执行。需要调整参数、排查失败或按已确认方案安装 KSL 时，查阅以下对应部分。

### 脚本公共约定

脚本路径为 `$SKILL_DIR/source-migration-scan/scripts/ai_migration_tool.py`，Python 3 标准库实现。工作目录在工程之外，二者互不包含。查看参数用 `python3 <脚本> <子命令> --help`。

`ensure` / `scan` 正常返回一行 JSON；`run` 原样透传工具标准输出和退出码，脚本自身的错误 JSON 写入 stderr。缺少必填参数、非法参数类型等 argparse 错误为 stderr 文本、退出码 2，不保证 JSON。其他前置错误可能只有：

~~~json
{"execution_status":"failed","error_code":2,"error":"build system is unknown; pass --build-system ..."}
~~~

失败时先按退出码、`error` 和日志定位，不使用上一轮摘要继续迁移。

### ensure：工具定位与校验

~~~bash
python3 "$SKILL_DIR/source-migration-scan/scripts/ai_migration_tool.py" ensure --work-dir "$WORK_DIR"
~~~

| 参数 | 默认值 / 作用 |
| --- | --- |
| `--work-dir <DIR>` | 必填，工作目录 |
| `--tool-dir <DIR>` | 指定包含 ai-migration 的目录；校验失败不回退其他来源 |
| `--archive <FILE>` | 使用本地 tar.gz；未传 tool-dir 时跳过环境变量和工作目录搜索，直接解压 |
| `--version <V>` | 优先参数，其次 AI_MIGRATION_TOOL_VERSION，默认 26.2.T5；仅影响下载 URL |
| `--download-base <URL>` | 优先参数，其次 AI_MIGRATION_TOOL_DOWNLOAD_BASE，默认 `https://kunpeng-repo.obs.cn-north-4.myhuaweicloud.com/Kunpeng%20DevKit`；只接受不含凭据、查询和片段的 HTTPS URL |
| `--no-download` | 本地搜索未命中时退出，不发起下载；显式 archive 仍可安装 |
| `--download-timeout <SEC>` | 单次下载网络超时，默认 60 秒，须大于 0 |
| `--retries <N>` | 下载失败重试次数，默认 2，范围 0～5；HTTP 4xx 不重试 |
| `--timeout <SEC>` | 工具 --help 校验超时，默认 30 秒，须大于 0 |

未指定目录或压缩包时，依次检查 `AI_MIGRATION_DIR` 和工作目录下三层内的 `DevKit-AI-Migration-Tool-*-Linux-Kunpeng/ai-migration`；多版本从高到低尝试，均不可用才下载。版本参数不限制本地工具包版本。

校验要求为 Linux aarch64 主机、aarch64 ELF、`porting src-mig --help` 成功。压缩包先解压到临时目录，拒绝越界路径、设备文件及指向包外的链接；同名旧工具包改名为 `.bak-<时间>` 保留。

成功字段为 `execution_status=ready`、`source`、`version`、`ai_migration_dir`、`binary`、`path_file`。路径写入 `$WORK_DIR/reports/ai_migration_path.txt`，包含导出的 AI_MIGRATION_DIR 和 AI_MIGRATION_BIN。常规查找/安装失败会清除该路径文件；参数或前置异常不保证执行清理，以本次退出码为准。

| 退出码 | 含义与处理 |
| --- | --- |
| 0 | 工具可用 |
| 2 | 参数错误，修正参数 |
| 3 | no-download 且本地未找到 |
| 4 | 下载失败 |
| 5 | 解压失败或压缩包内容不安全 |
| 6 | 目录或二进制校验失败，主机不符时需在鲲鹏环境执行 |
| 1 | 其他执行错误，查看 error |

常规定位、安装失败 JSON 还包含最近 5 条 `attempts`、`download_url`、`portal` 和 `next_actions=["provide_path","download","abort"]`。`next_actions` 是脚本的处理建议，不直接映射为选项卡；退出码 3～6 时向用户确认「重试或手动下载」「中止」，并提示已有工具包目录可通过 Other/其他的自定义输入提供：

- 自定义输入目录：取得路径后用 `ensure --work-dir "$WORK_DIR" --tool-dir <目录>` 重新校验。
- 重试或手动下载：确认重试后重新 ensure；已下载压缩包则传 `--archive <tar.gz>`。手动下载入口为 https://kunpeng-community.rnd.huawei.com/zh/developer/devkit/downloadNew ，选择 Linux-Kunpeng 包。
- 中止：停止阶段 4，不进入源码修改。

### scan：扫描及汇总

~~~bash
python3 "$SKILL_DIR/source-migration-scan/scripts/ai_migration_tool.py" scan \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR"
~~~

| 参数 | 默认值 / 作用 |
| --- | --- |
| `--project-root <DIR>` / `--work-dir <DIR>` | 必填；工程目录必须存在，二者互不包含 |
| `--build-system <SYSTEM>` | 可选 bazel/cmake/make/automake/blade/scons/other；未传时读取同一工程、execution_status=completed 的 environment_result.json |
| `--threads <N>` | 默认 CPU 数的一半且至少 1；显式值须为正整数 |
| `--scan-timeout <SEC>` | 默认不限制；设置后分别用于扫描和汇总命令，须大于 0 |

Automake 映射为 make，SCons 映射为 other。Automake 在扫描前运行 configure 生成 Makefile。脚本固定输出全部报告格式，在 `reports/devkit-<时间戳>/` 新建报告目录，同一秒重复调用追加序号。

脚本依次执行工具原生命令：

~~~text
ai-migration porting src-mig -i <PROJECT_ROOT> -b <bazel|cmake|make|blade|other> -r all -np <N> -o <REPORT_DIR>
ai-migration source-migration scan <REPORT_DIR> --work-dir <WORK_DIR>
~~~

日志为 `reports/devkit-scan.log` 和 `logs/devkit-summary.log`。开始扫描前，将旧摘要移到本轮目录中的 `previous-devkit_summary.json`；汇总失败产物保存为 `failed-devkit_summary.json`。成功要求汇总退出 0、本轮 summary.txt 存在、devkit_summary.json 可解析且根节点为对象。

| 结果 | 输出字段 |
| --- | --- |
| 成功 | status=completed、build_system、build_flag、threads、report_dir、scan_log、summary_log、scan_returncode、summary_returncode、summary_txt、summary_json |
| 扫描失败（7） | status=scan_failed，扫描信息、scan_returncode 和 log_tail；没有汇总结果字段 |
| 汇总失败（8） | status=summary_failed，扫描及汇总信息、summary_returncode、log_tail；产物缺失/无效时还有 error |
| 前置失败 | execution_status=failed、error_code、error；不保证已有 report_dir / log_tail |

7 中 `scan_returncode=124` 表示超时，126 表示无法启动；8 中 `summary_returncode=0` 仍可能表示产物缺失/无效。2 为参数或构建类型错误，125 为工具未就绪，1 为其他异常。

二进制无法启动、段错误、缺动态库或不支持子命令时，先重新 ensure 校验。无效包需更换时保留旧包再获取；仍失败向用户确认，不改用另一个来源不明的扫描程序。

### run：原生命令透传

~~~bash
python3 "$SKILL_DIR/source-migration-scan/scripts/ai_migration_tool.py" run --work-dir "$WORK_DIR" -- \
  source-migration read-summary categories --work-dir "$WORK_DIR"
~~~

`--` 前的 work-dir 用于定位已校验工具；后面的参数全部传给工具，因此原生命令的 work-dir 仍需传一次。工具路径失效返回 125，重新 ensure。需要 shell 直接调用时先读取路径文件中的导出变量，不重新 find 或推测安装路径，不调用工具包内部实现脚本。

#### 报告汇总与读取

正常 scan 已完成汇总。仅在退出码 8 且修复汇总问题后，单独重跑：

~~~bash
python3 "$SKILL_DIR/source-migration-scan/scripts/ai_migration_tool.py" run --work-dir "$WORK_DIR" -- \
  source-migration scan "<本轮 report_dir>" --work-dir "$WORK_DIR"
~~~

生成 `<report_dir>/summary.txt` 和 `$WORK_DIR/reports/devkit_summary.json`。单独重跑后确认这两个文件为本轮产物、JSON 有效，再用于适配；run 本身仅透传，不执行 scan 包装层的产物校验。原生汇总退出码：0 成功、1 环境/目录错误、2 无 CSV 或仅有 HTML、3 表头不兼容、4 JSON 输出失败。CSV 列索引与 jq/awk 降级由工具处理，无需自行复制解析逻辑。

读取格式为 `source-migration read-summary <FIELD> [CATEGORY] --work-dir <DIR>`：

| FIELD | 输出 / 作用 |
| --- | --- |
| rule_categories | Rule 类别，每行一个 |
| categories | category、total、rule 三列统计 |
| rule_detail_sample | [CATEGORY] LOCATION: SUGGESTION 明细样例 |
| all | 以上三段 |
| has_rule | 是否存在 Rule |
| has <CATEGORY> | 指定类别是否在 Rule 列表中 |

原生 read-summary 退出码：0 成功或条件满足、1 参数/文件错误、2 字段无效、11 无 Rule、12 未找到类别、13 降级解析格式错误。11/12 为条件结果，其余失败需排查，不能当作“无问题”。scan / read-summary 的 `--work-dir` 别名为 `-w`，未传时工具默认使用 ./output；本流程始终显式传 WORK_DIR。

#### 安装 KSL

仅在扫描命中 INTRINSICS / INTRINSICS_LIBRARY Rule 且用户选择 ksl 时执行：

~~~bash
python3 "$SKILL_DIR/source-migration-scan/scripts/ai_migration_tool.py" run --work-dir "$WORK_DIR" -- \
  source-migration install-ksl --work-dir "$WORK_DIR"
~~~

原生命令不接受位置参数，仅使用 `--work-dir`；run 继承终端输入以支持必要的安装交互。工具负责下载重试、解压、选择 dnf/yum/rpm、安装及验证。stdout 输出 `KSL_INCLUDE=<路径>`、`KSL_LIB=<路径>`，并写入 `reports/ksl_path.txt`：

~~~bash
source "$WORK_DIR/reports/ksl_path.txt"
~~~

编译使用实际路径，不硬编码常见的 /usr/local/ksl。核对 avx2ki.h、libavx2ki.so 后添加 include、lib 和 -lavx2ki -lm；仅作用于 aarch64 分支。

原生 install-ksl 退出码：0 成功、1 环境/工具缺失、2 下载失败/不完整、3 解压失败、4 无 RPM、5 安装失败、6 安装验证失败、7 路径写入失败。按对应网络、压缩包、包结构、依赖、安装路径或文件权限定位。

