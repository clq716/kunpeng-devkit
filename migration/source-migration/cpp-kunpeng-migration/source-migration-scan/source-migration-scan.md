# 阶段 4：源码迁移扫描与适配

本文档描述如何运行华为鲲鹏 DevKit 对源码进行 x86 兼容性扫描，以及如何根据扫描报告对源码进行架构适配修改。

> **范围说明**：本文档涵盖 DevKit 工具调用、源码修改方法，以及构建系统配置的架构适配。

> **前置条件**：阶段 3 用户确认已完成，私有依赖的 kunpeng 兼容性信息已获取。

***

## 4.1 运行 DevKit 扫描

### 4.1.1 定位并验证 AI Migration Tool

源码扫描及配套原子能力均已集成在包含 `ai-migration` 可执行文件的 Kunpeng AI Migration Tool 中。本节统一通过 `${AI_MIGRATION_DIR}/ai-migration` 调用，不再定位、下载或维护独立扫描组件。

阶段 4 开始前运行工具包定位脚本：

```bash
bash "$SKILL_DIR/source-migration-scan/scripts/ai_migration_tool.sh" --work-dir "$WORK_DIR"
```

脚本按 `/opt/kunpeng-migration/tools` → `$WORK_DIR`（多版本取最高版本）→ `source-migration-scan/assets/migration-tools.json` 中的 `download_url` 直链下载的顺序定位工具包，校验 `porting src-mig --help` 可用后将路径写入 `$WORK_DIR/reports/ai_migration_path.txt`，并向 stdout 输出一行 JSON 摘要：

```json
// 成功（exit 0）
{"execution_status":"ready","source":"<opt_tools|work_dir|download|user|archive>","ai_migration_dir":"<工具包目录绝对路径>","binary":"<ai-migration可执行文件绝对路径>","path_file":"<ai_migration_path.txt绝对路径>"}
// 失败（exit 非 0）
{"execution_status":"failed","error_code":"<退出码>","error":"<失败原因说明>","portal":"<DevKit下载门户URL>"}
```

后续步骤调用前先加载路径配置：

```bash
source "$WORK_DIR/reports/ai_migration_path.txt"
```

默认直链下载、解压或校验失败时（脚本返回非 0 并输出失败原因），向用户说明原因并提问（说明中提及门户 URL 时一律使用可点击的 Markdown 链接格式）：

```
question: "默认 AI Migration Tool 直链下载失败，如何继续阶段 4 扫描？（若本地已有工具包目录或压缩包，请选 Other/其他，在自定义输入中给出路径）"
options:
  - id: download       label: "确认重试或手动下载 AI Migration Tool"
  - id: abort          label: "中止阶段 4"
```

按用户选择处理：

- **provide\_path**：用户给出包含 `ai-migration` 的目录或 `.tar.gz` 压缩包，传 `--tool-dir <目录>` 或 `--archive <路径>` 重新执行脚本
- **download**：用户确认重试时重新执行脚本；手动下载时从 DevKit 门户获取 `Linux-Kunpeng` 工具包（向用户输出时必须用可点击的 Markdown 链接格式 `[DevKit 下载门户](https://kunpeng-community.rnd.huawei.com/zh/developer/devkit/downloadNew)`，不要输出裸文本 URL），传 `--archive <路径>`
- **abort**：终止阶段 4，不进入 4.2

前两种路径脚本均保存到 `/opt/kunpeng-migration/tools` 并完成校验与路径写入；校验失败回到本提问，就绪后进入 4.1.2。

#### 4.1.1.1 AI Migration Tool 命令接口

源码扫描调用格式：

```bash
"${AI_MIGRATION_DIR}/ai-migration" porting src-mig [参数]
```

| 命令 | 参数/选项 | 含义 |
| --- | --- | --- |
| `porting src-mig` | `-i <PROJECT_ROOT>` | 待扫描的项目根目录 |
|  | `-s <c\|c++\|asm\|fortran\|go\|python\|java\|scala>` | 扫描语言类型，多值逗号分隔；**默认 `c, c++, asm`（不含 fortran）**，含 Fortran 源文件的项目必须显式声明，取值规则见 4.1.2 |
|  | `-f <flang*\|gfortran*>` | Fortran 编译器版本（`flang2.1.0`~`flang5.0.0` / `gfortran7/8/9/12`），默认 `flang2.5.0.1`；`-s` 含 `fortran` 时按项目实际编译器传入 |
|  | `-b <bazel\|cmake\|make\|blade\|other>` | 项目构建系统；取值规则见 4.1.2 |
|  | `-r <all\|csv\|html\|json>` | 报告格式；本流程使用 `all`，确保后续摘要命令可读取 CSV |
|  | `-np <THREADS>` | 扫描并发线程数；本流程使用 CPU 数的一半且至少为 1 |
|  | `-o <REPORT_DIR>` | 扫描报告输出目录 |

配套原子命令调用格式：

```bash
"${AI_MIGRATION_DIR}/ai-migration" source-migration <subcommand> [参数]
```

| 子命令 | 调用格式 | 参数/选项 | 含义与输出 |
| --- | --- | --- | --- |
| `scan` | `source-migration scan <REPORT_DIR> [--work-dir <DIR>]` | `<REPORT_DIR>`：4.1.3 生成的扫描报告目录；`--work-dir/-w <DIR>`：摘要和日志工作目录，未传时为 `./output` | 流式汇总 CSV 报告，生成 `<REPORT_DIR>/summary.txt` 和 `<DIR>/reports/devkit_summary.json`；无 CSV 或仅有 HTML 报告时返回退出码 2 |
| `read-summary` | `source-migration read-summary <FIELD> [CATEGORY] [--work-dir <DIR>]` | `<FIELD>`：`rule_categories`、`categories`、`rule_detail_sample`、`all`、`has_rule`、`has`；`[CATEGORY]`：仅 `FIELD=has` 时传入类别名；`--work-dir/-w <DIR>`：摘要所在工作目录，未传时为 `./output` | 读取 JSON 摘要；`has_rule`/`has` 同时通过 stdout 和退出码表达判断结果 |
| `install-ksl` | `source-migration install-ksl [--work-dir <DIR>]` | `--work-dir <DIR>`：工作目录，未传时为 `./output` | 下载、解压、安装并验证 KSL，stdout 输出 `KSL_INCLUDE=<路径>`、`KSL_LIB=<路径>`，并写入 `<DIR>/reports/ksl_path.txt` |
| `install-kml` | `source-migration install-kml [--work-dir <DIR>]` | `--work-dir <DIR>`：工作目录，未传时为 `./output` | 下载、解压、安装并验证 BoostKit KML，stdout 输出 `KML_ROOT=<路径>`、`KML_INCLUDE=<路径>`、`KML_LIB=<路径>`，并写入 `<DIR>/reports/kml_path.txt` |

命令参数的边界约定：`install-ksl`/`install-kml` 不接受位置参数；`scan` 必须传入报告目录；`read-summary` 必须传入字段名，使用 `has` 时还必须传入类别名。`-w` 是 `scan`/`read-summary` 的 CLI 别名；`install-ksl`/`install-kml` 使用 `--work-dir`。后续步骤不得绕过 `ai-migration` 去定位工具包内部脚本或用 `python3` 调用其内部实现。

退出码：`scan` 为 `0` 成功、`1` 环境校验、`2` 无 CSV 或仅有 HTML 报告、`3` 表头不兼容、`4` JSON 输出失败；`read-summary` 为 `0` 条件满足、`1` 参数/文件错误、`2` 字段无效、`11` 无 Rule、`12` 未找到类别、`13` 降级解析格式错误；`install-ksl` 为 `0` 成功、`1` 环境校验、`2` 下载失败/不完整、`3` 解压失败、`4` 未找到 RPM、`5` RPM 安装失败、`6` 安装验证失败、`7` 路径持久化失败；`install-kml` 为 `0` 成功、`1` 环境校验、`2` 下载失败/不完整、`3` 解压失败、`4` 未找到安装包、`5` 安装失败、`6` 安装验证失败、`7` 路径持久化失败。

### 4.1.2 确认扫描参数

根据阶段 1的构建系统检测结果，确定 `-b` 参数：

| 构建系统 | `-b` 参数值 |
| --- | --- |
| Bazel | `bazel` |
| CMake | `cmake` |
| Make/Makefile | `make` |
| Automake（先 configure 再 make） | `make` |
| Blade | `blade` |
| SCons/其他 | `other` |

> **Automake 前置要求**：Automake 项目在执行 DevKit 扫描前，**必须先运行 `./configure`** 生成 `Makefile`，否则 DevKit 会扫描不全， -b参数值为 make。

**Fortran 源文件普查**（确定 `-s`/`-f` 参数值，结果供 4.1.3/4.2.5 使用）：

```bash
FORTRAN_COUNT=$(find "$PROJECT_ROOT" -type f \( -iname "*.f" -o -iname "*.for" -o -iname "*.f90" -o -iname "*.f95" -o -iname "*.f03" -o -iname "*.f08" -o -iname "*.F" -o -iname "*.F90" \) | wc -l)
echo "FORTRAN_SOURCE_COUNT=$FORTRAN_COUNT" | tee "$WORK_DIR/reports/fortran_census.txt"
```

> **`-s` 默认值 `c, c++, asm` 不含 fortran**：混合项目的 Fortran 源文件不显式声明就会被跳过。按普查结果取值：
>
> | 普查结果 | `-s` 取值 | `-f` 取值 |
> | --- | --- | --- |
> | `FORTRAN_COUNT=0` | 省略 `-s`（用默认 `c, c++, asm`） | 省略 |
> | `FORTRAN_COUNT>0` | `'c, c++, asm, fortran'` | 项目实际 Fortran 编译器（如 `gfortran9`；未知时省略，用默认 `flang2.5.0.1`） |
>
> 扫描器对 Fortran 的识别能力（MKL 函数、`INCLUDE`/`USE` 语句、Fortran intrinsics、编译器命令选项）内置于工具包，`-s` 声明 `fortran` 后自动生效。

### 4.1.3 执行扫描

```bash
DEVKIT_REPORT_DIR="$WORK_DIR/reports/devkit-$(date +%Y%m%d%H%M%S)"
mkdir -p "$DEVKIT_REPORT_DIR"

set -o pipefail
THREADS=$(( $(nproc) / 2 ))
(( THREADS < 1 )) && THREADS=1

"${AI_MIGRATION_DIR}/ai-migration" porting src-mig \
  -i "$PROJECT_ROOT" \
  -s <'c, c++, asm'|'c, c++, asm, fortran'> \
  -b <bazel|cmake|make|blade|other> \
  -r all \
  -np "$THREADS" \
  -o "$DEVKIT_REPORT_DIR" \
  2>&1 | tee "$WORK_DIR/reports/devkit-scan.log"
SCAN_RC=${PIPESTATUS[0]}
(( SCAN_RC == 0 )) || exit "$SCAN_RC"
```

> 参数取值：`-r all` 输出全部报告格式（json/html/csv）；`-np` 取 CPU 数一半避免占满；`-s`/`-f` 按 4.1.2 普查结果取值。

> **扫描命令调不起来时**：若 `"${AI_MIGRATION_DIR}/ai-migration" porting src-mig` 无法启动（命令找不到、二进制报错、段错误、缺动态库或不支持该子命令等），不要尝试获取其他扫描可执行文件。回到 4.1.1 重新校验工具包架构和 `porting src-mig --help`；当前工具包无效时，按默认配置重新获取 AI Migration Tool，仍失败再向用户提问。

### 4.1.4 读取并汇总扫描报告

> **重要约束**：本节通过 AI Migration Tool 的报告汇总命令流式处理报告，输出压缩型摘要文件。

使用命令流式读取并汇总扫描报告：

```bash
"${AI_MIGRATION_DIR}/ai-migration" source-migration scan "$DEVKIT_REPORT_DIR" --work-dir "$WORK_DIR"
```

> 输出 `$DEVKIT_REPORT_DIR/summary.txt` 与 `$WORK_DIR/reports/devkit_summary.json`。退出码：`0` 成功、`1` 环境校验失败、`2` 无 CSV/仅有 HTML、`3` 表头不兼容、`4` JSON 输出失败；失败时按对应环节（目录/文件存在性、表头兼容性、磁盘/权限）排查。JSON 摘要生成内置 jq → awk 自动降级（纯 shell，无需手动干预），任何环境均可生成；降级路径需严格校验时事后执行 `jq . devkit_summary.json`。

**读取 JSON 摘要供后续阶段使用：**

```bash
"${AI_MIGRATION_DIR}/ai-migration" source-migration read-summary <field> --work-dir "$WORK_DIR"
```

> 支持字段：`rule_categories`（Rule 级类别列表，用于 4.2.0-prelude/4.2.0/4.2.5 触发判定）、`categories`（类别统计 `category<TAB>total<TAB>rule`）、`rule_detail_sample`（`[CATEGORY] LOCATION: SUGGESTION`）、`all`（依次输出以上三段）、`has_rule`（判定 Rule 类别非空）、`has <CATEGORY>`（判定指定类别在 Rule 列表中）。退出码：`0` 成功/条件满足、`1` 参数/环境错误、`2` 字段无效、`11` Rule 类别列表为空、`12` 未找到类别。
>
> **后续阶段读取约定**：4.2.0-prelude、4.2.0、4.2.5 等章节统一通过 `"${AI_MIGRATION_DIR}/ai-migration" source-migration read-summary <field> --work-dir "$WORK_DIR"` 读取摘要，**不得**直接 `cat` 报告 CSV 文件或内联 `jq`/`awk` 代码，避免上下文膨胀与工具可用性判断逻辑散落。

**理解报告中的问题修改级别：**

| DevKit 问题修改级别 | 修改策略 |
| --- | --- |
| 规则项（Rule） | 必须逐条处理。按 4.1.6 有证据关闭的 x86 分支误报保留处置记录，其余仍按 DevKit 建议修改 |
| 建议项（Suggestion） | 逐条评估 DevKit 建议：可安全替换的直接替换；无法确定影响的将处置决定（替换/不替换及理由）记录到 `$WORK_DIR/reports/user_decisions.txt`，禁止静默跳过 |

**报告中常见问题类型（PortingCategory）及对应修改级别：**

| 问题类型 | 修改级别 | 说明 |
| --- | --- | --- |
| `INTRINSICS_LIBRARY`（avx2ki_option） | **Rule（必须）** | 需添加 avx2ki 编译选项并安装 KSL 包；具体替代方案由阶段 2 用户决策决定（KSL/avx2ki 或开源 NEON） |
| `COMPILER_OPTION`（-mavx/-mavx2 等不支持选项） | **Rule（必须）** | 鲲鹏不支持，必须移除或替换 |
| `ATTRIBUTE`（x86 专属头文件） | **Rule（必须）** | 必须放入 x86 宏分支保护 |
| `INTRINSICS`（`_mm*` 等 intrinsic 函数） | **Rule（必须）** | 必须使用 avx2ki.h 或 sse2neon.h 替代；具体替代方案由阶段 2 用户决策决定（KSL/avx2ki 或开源 NEON） |
| `INVALID_CATEGORY`（MKL 函数如 cblas_sgemm） | **Rule（必须）** | 必须替换为 KML 函数或 OpenBLAS 函数；具体替代方案由阶段 2 用户决策决定（KML 或 OpenBLAS） |
| `COMPILER_BUILTIN`（__builtin_cpu_supports 等） | **Rule（必须）** | 鲲鹏不支持，必须移除或改写 |
| `COMPILER_OPTION`（-fsigned-char/-march 等建议选项） | Suggestion（建议） | 建议添加以提升兼容性和性能 |
| `PRECOMPILED_MACRO`（#if 缺少 aarch64 分支） | Suggestion（建议） | 建议补充 `#elif defined(__aarch64__)` 分支 |
| `BUILTIN_ASSEMBLES`（x86 内联汇编指令） | Suggestion（建议） | 建议改为 ARM 等价指令或跨平台替代 |

### 4.1.5 获取替换建议（处理报告条目前的必经步骤）

> **执行要求**：完成 4.1.6 后，对仍需适配的报告条目按以下步骤确定替换内容。Suggestion 已含明确替换接口名时进入 4.2 对应小节。

**步骤 1 — 检查 Suggestion**：读取 `devkit_summary.json` / `summary.txt` 中条目的 Suggestion 字段；含明确替换接口名时采用，不含则进入步骤 2。

**步骤 2 — 解析 `*_en.json` 详细报告**：4.1.3 扫描使用 `-r all`，`$DEVKIT_REPORT_DIR` 下会生成 `*_en.json` 详细报告（含逐条目完整 description/suggestion 字段）。按「文件 + 行号」定位对应条目，提取替换建议：

```bash
ls "$DEVKIT_REPORT_DIR"/*_en.json
# 按 location（文件+行号）过滤条目，读取该条目的完整 suggestion 字段作为替换内容
```

**步骤 3 — patch 兜底**：步骤 2 仍无替换内容时，检查 `$DEVKIT_REPORT_DIR` 下是否存在 DevKit 生成的补丁文件（`*.patch` / `*.diff`），直接读取补丁内容获取替换代码。

**步骤 4 — 规则库映射**：以上均无替换内容时，必须用文件读取工具**打开并读取**下表对应规则文件，依据其中的映射关系确定替换接口、头文件与链接库：

| 报告类别 | 规则文件 |
| --- | --- |
| MKL 及库映射（BLAS/LAPACK/VML/FFT/SPBLAS/SOLVER/SCALAPACK） | [references/mkl-migration.md](./references/mkl-migration.md) |
| INTRINSICS / INTRINSICS_LIBRARY | [references/intrinsics-migration.md](./references/intrinsics-migration.md) |
| INLINE_ASM | [references/inline-asm-migration.md](./references/inline-asm-migration.md) |
| 头文件 / 编译选项 | [references/x86-header-migration.md](./references/x86-header-migration.md) / [references/header-compiler-option-rules.md](./references/header-compiler-option-rules.md) / [references/build-system-flags.md](./references/build-system-flags.md) |

**步骤 5 — 主动发现（目标机头文件 + agent 语义推理）**：步骤 4 规则库仍无映射时，按顺序主动查找替换依据，**禁止直接跳到宏隔离**：

1. **目标机头文件原型**：`grep -rn "<符号名>" "$KML_INCLUDE/"` 命中原型时，按 [references/mkl-migration.md](./references/mkl-migration.md) 路由的 KML 接口使用门槛验证后采用
2. **agent 语义推理**：基于 KML 子库语义映射（如 `Dfti*` → kml_fft 结构改写、稀疏接口 → KML_SPBLAS）推理替换方案，仅在结论明确（目标接口在官方开发指南或 `$KML_INCLUDE` 头文件中可查证）时采用，代码注释标注 `/* agent 推理替换，请复核 */`
3. 本步骤第 1/2 档替换均须登记到 `$WORK_DIR/reports/agent_free_replacements.txt`（一行一条：`符号 | 文件:行号 | 替换为 | 证据级别（头文件原型/语义推理）`），供阶段 6 汇总供用户复核

**输出**：替换内容落实后回到 4.2 对应小节执行修改；5 个步骤均确认无对应实现的功能点，按 4.2 最小修改原则以宏隔离保留，不得删除，并执行以下两项：

- **无对应清单留痕**：将「位置（文件+行号）、问题类型（函数/头文件/编译选项/汇编）、处置方式（宏隔离保留 x86 路径/降级实现/禁用分支）」汇总记录到 `$WORK_DIR/reports/no_replacement.txt`，供用户事后审计哪些功能被降级或禁用。
- **核心功能须用户确认**：确认无对应的功能点属于核心功能（非可选的性能优化路径）时，**必须向用户提问**确认处置方式（保留 x86 路径仅在 x86 可用 / 降级实现 / 禁用该功能），不得由 agent 自行选择禁用。

### 4.1.6 亲和分析（修改前，只读）

DevKit 扫描和汇总完成后，由主 agent 读取 [affinity-analysis/SKILL.md](../affinity-analysis/SKILL.md)，使用本任务的 `PROJECT_ROOT` 源码副本与 `WORK_DIR`。主流程的 `SKILL_DIR` 仍指向主 Skill，子模块文档中的 `SKILL_DIR` 在本次调用中对应 `AFFINITY_DIR="$SKILL_DIR/affinity-analysis"`。本节及 4.2.8 即子模块的流水线接入点，复用已有 DevKit 报告，不重复执行独立轨道的环境准备、源码复制或 DevKit 扫描。

1. **跨架构预判**：运行以下命令，按子模块 §5.1～5.2、§6.1 复核 `kind=dualarch` 的候选。只对有证据的目标文件或具体 x86 分支关闭对应误报，按文件/分支位置留痕于预判工作集的 `decision` 与 `identified_issues`。文件含 ARM 分支不构成整文件排除依据，构建路径不明时保留 DevKit 条目；原始扫描报告保留。占位项留到 4.2.8。

   ```bash
   AFFINITY_DIR="$SKILL_DIR/affinity-analysis"
   python3 "$AFFINITY_DIR/scripts/scan_dualarch.py" \
     --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
     --out "$WORK_DIR/reports/dualarch-pre-workset.json"
   ```

2. **内存及数据对齐**：执行 [对齐专项分析](../affinity-analysis/references/affinity-analyze.md) 的只读流程。该文档所称的「阶段 4.1.5」在本主流程对应本节。先采集目标机缓存行参数，再将用户的排除目录传给候选收集命令，按"单独校验 JSON → 生成 Markdown → 核对二者"的顺序产出 `$WORK_DIR/reports/affinity-analyze/affinity_report.json` 和对应 Markdown 报告。CacheLine 不修改源码：源码有按固定 64B 当作缓存行使用的位置、且目标机任一级实测为 128B 时，列出位置并附一句提示；三级查全且均为 64B 时不展示清单；其余情形不展示清单，层级不全时只写"暂不能判断是否存在差异"，不展开位置表。

DevKit 即使零命中也执行本节与 4.2.8。某专项缺失或失败时，记录原因并跳过受影响的专项改动，保留常规迁移及其他可执行专项；缺失报告不能记作零命中。三个 Python 扫描器未提供用户排除目录参数，语义判定和改动仍须遵守用户范围，保留原始候选及排除处置记录。

## 4.2 源码/构建适配修改

扫描完成后，按以下顺序进行源码与构建配置适配。所有修改须遵循**双架构兼容**原则：修改后 x86 和 kunpeng 均能正常编译，不删除任何原有的 x86 实现。

> **最小修改原则（强制，迁移前后文件内容不得缺失）**：
>
> 1. **只改报告条目指向的位置**：仅修改 DevKit 报告或 4.2.8 专项结论指向的代码及其必要依赖，不重排、不重构、不"顺手"清理无关代码，不整文件重写。
> 2. **禁止以删除代替迁移**：x86 专属内容（intrinsics、内联汇编、专有头文件、MKL 调用）一律用架构宏隔离保留原实现；无 aarch64 对应实现的功能，用 `#if defined(__x86_64__)` 保留原路径 + `#else` 分支给出降级实现或 `/* TODO: aarch64 无对应，暂走 x86 禁用 */`，**不得直接删除函数、调用点、代码块或整个文件**。
> 3. **结果复核**：迁移后单文件行数不应大幅缩减（仅允许减少被替换的行）；完成后按 4.3.4 用 `git diff --numstat` 复核，出现"删除行远多于新增行"的文件必须回查是否误删内容。

> **修改顺序**：
> 1. 4.2.0-prelude（确定 AVX/MKL 替代策略）— 须最先完成，读取阶段 2 用户决策，确定后续 4.2.0~4.2.5 采用的替代方案
> 2. 4.1.5（获取替换建议）— 处理报告条目前执行：Suggestion 无明确替换接口名的条目，按步骤依次加载 `*_en.json` 报告、patch 兜底、规则库映射，形成替换内容后再修改
> 3. 4.2.0（安装 avx2ki KSL 库）— **仅当报告中存在 `INTRINSICS_LIBRARY`（avx2ki_option）或 `INTRINSICS` 类型的 Rule 级别问题，且用户在阶段 2 选择鲲鹏方案 KSL/avx2ki 时执行**；若用户选择开源 NEON 方案则跳过 KSL 安装，改走 4.2.0-alt
> 4. 4.2.1（aarch64 全局编译选项）— 编译前必做基础配置
> 5. 4.2.2 ~ 4.2.7 按 DevKit 扫描报告和 4.1.6 的处置结论处理源码问题（Rule 级别优先）
> 6. 4.2.8 在常规适配应用到副本后执行专项改造

> **规则检索总入口**：全部"头文件替换 + 编译选项替换"规则按「DevKit 扫描分类 × 用户决策（`AVX_STRATEGY`/`MKL_STRATEGY`）× 修改级别（Rule/Suggestion）」交叉索引，必须读取 [references/header-compiler-option-rules.md](./references/header-compiler-option-rules.md)；命中规则类别后打开对应锚点文档获取完整模板。

***

### 4.2.0-prelude 确定 AVX / MKL 替代策略

> **本节须最先执行**：从阶段 3 写入的 `$WORK_DIR/reports/user_decisions.txt` 读取用户对 AVX 指令和 MKL 库的替代决策，确定后续 4.2.0~4.2.5 各节采用的替代方案。两个维度相互独立，分别判定。

读取并解析用户决策文件：

```bash
cat $WORK_DIR/reports/user_decisions.txt
```

按用户选择确定两个策略变量（写入本次执行上下文，供后续各节分支使用）：

| 决策维度 | 阶段 2 用户选项 | 策略变量取值 | 后续执行路径 |
|---------|---------------|------------|-----------|
| AVX 指令替代 | 使用鲲鹏加速库 KSL | `AVX_STRATEGY=ksl` | 4.2.0 安装 KSL + avx2ki.h 兼容层（4.2.2/4.2.3 鲲鹏侧引入 `<avx2ki.h>`） |
| AVX 指令替代 | 使用 NEON 替代 AVX | `AVX_STRATEGY=neon` | 跳过 4.2.0 KSL 安装，改走 4.2.0-alt；4.2.2/4.2.3 鲲鹏侧引入 `<arm_neon.h>` 并手写 NEON 实现 |
| AVX 指令替代 | 禁用 | `AVX_STRATEGY=disable` | 4.2.3 策略 C（整体禁用该功能） |
| MKL 库替代 | 使用鲲鹏数学库 KML 替代 MKL | `MKL_STRATEGY=kml` | 4.2.5 走 KML 路径（安装 KML、切换链接库） |
| MKL 库替代 | 使用 OpenBLAS 替代 MKL | `MKL_STRATEGY=openblas` | 4.2.5 走 OpenBLAS 路径（安装 OpenBLAS、切换链接库） |
| MKL 库替代 | 禁用 | `MKL_STRATEGY=disable` | 4.2.5 整体禁用该模块 |

> **未读取到决策时的兜底**：若 `user_decisions.txt` 中缺失对应决策项，**必须向用户提问**确认 AVX 与 MKL 的替代方案，不得自行假定。

***

### 4.2.0 安装 avx2ki KSL 库（按需执行，Rule 级别）

> **触发条件**（须同时满足）：
> 1. DevKit 扫描报告中存在以下任一情况：
>    - 报告中有 `PortingCategory.INTRINSICS_LIBRARY`（avx2ki_option）类型的 **Rule** 级别条目
>    - 报告中有 `PortingCategory.INTRINSICS` 类型的 **Rule** 级别条目，且建议使用 `avx2ki.h` 进行替换
> 2. **`AVX_STRATEGY=ksl`**（用户在阶段 2 选择鲲鹏加速库 KSL 方案）
>
> 若报告中**不存在**上述条目，**跳过本节**，直接进入 4.2.1。
>
> 若报告中存在上述条目但 **`AVX_STRATEGY=neon`**（用户选择开源 NEON 方案），**跳过本节 KSL 安装**，改走 [4.2.0-alt 安装/准备 NEON 开源实现](#4.2.0-alt)。
>
> 满足触发条件时**必须执行**：需在鲲鹏平台上安装 KSL（Kunpeng Standard Library）以提供 `avx2ki.h` 头文件和 `libavx2ki.so` 动态库，使 x86 AVX/SSE intrinsics 映射到鲲鹏 NEON 指令。

#### 4.2.0.1 下载并安装 BoostKit KSL 包

通过 AI Migration Tool 的 KSL 安装命令完成下载、解压、安装 RPM 及验证，命令封装了重试、完整性校验、RPM 工具自动选择（dnf > yum > rpm）和路径持久化逻辑：

```bash
"${AI_MIGRATION_DIR}/ai-migration" source-migration install-ksl --work-dir "$WORK_DIR"
```

> **命令前置条件**：`${AI_MIGRATION_DIR}/ai-migration` 已在 4.1.1 验证；`--work-dir "$WORK_DIR"` 指向阶段 1 创建的工作目录。
>
> **命令输出**：
> - stdout 打印 `KSL_INCLUDE=<路径>` 与 `KSL_LIB=<路径>`
> - 路径同时写入 `$WORK_DIR/reports/ksl_path.txt`，供后续编译选项使用
>
> 退出码见 4.1.1.1 的 install-ksl 说明（`0` 成功，`1`~`7` 为环境校验/下载/解压/无 RPM/RPM 安装/安装验证/路径写入失败）；失败时按对应环节（网络、zip 完整性、RPM 依赖、安装路径、磁盘/权限）排查后重试。

#### 4.2.0.2 读取安装路径

命令执行成功后，从 `$WORK_DIR/reports/ksl_path.txt` 读取后续编译选项所需的路径：

```bash
# 读取命令持久化的安装路径
source "$WORK_DIR/reports/ksl_path.txt"
echo "KSL_INCLUDE=$KSL_INCLUDE"
echo "KSL_LIB=$KSL_LIB"
```

> **默认安装路径**：KSL 通常安装至 `/usr/local/ksl/`，即：
> - 头文件：`/usr/local/ksl/include/avx2ki.h`
> - 动态库：`/usr/local/ksl/lib/libavx2ki.so`

***

### 4.2.0-alt 准备开源 NEON 实现（按需执行，`AVX_STRATEGY=neon` 时走本节）

> **触发条件**（须同时满足）：
> 1. DevKit 扫描报告中存在 `INTRINSICS_LIBRARY`（avx2ki_option）或 `INTRINSICS` 类型的 **Rule** 级别条目
> 2. **`AVX_STRATEGY=neon`**（用户在阶段 2 选择「使用 NEON 替代 AVX」开源方案）
>
> 本节不安装 KSL/avx2ki，改为使用 ARM 原生 NEON intrinsics（`<arm_neon.h>`）替代 x86 AVX/SSE intrinsics。NEON 头文件随 GCC/Clang aarch64 工具链自带，无需额外下载安装。

#### 4.2.0-alt.1 确认 NEON 工具链可用

```bash
# 确认 aarch64 工具链自带 arm_neon.h
find /usr -name "arm_neon.h" 2>/dev/null | head -3

# 确认 NEON intrinsics 可编译（aarch64 默认启用 NEON）
echo '#include <arm_neon.h>
float32x4_t test(float32x4_t a, float32x4_t b){ return vaddq_f32(a,b); }' \
  | gcc -xc - -c -o /dev/null 2>&1 && echo "NEON 可用" || echo "NEON 不可用，请检查工具链"
```

#### 4.2.0-alt.2 NEON 方案与 avx2ki 方案的差异说明

| 对比项 | avx2ki（KSL，`AVX_STRATEGY=ksl`） | NEON（开源，`AVX_STRATEGY=neon`） |
|--------|--------------------------------|--------------------------------|
| 头文件 | `<avx2ki.h>` | `<arm_neon.h>` |
| 代码改动量 | 小（`_mm*` 函数调用保持不变，由 avx2ki 映射） | 大（需将 `_mm*` 调用手动改写为 `v*` NEON intrinsics） |
| 额外依赖 | 需安装 KSL 库并链接 `-lavx2ki` | 无额外依赖，工具链自带 |
| 性能 | 鲲鹏优化 | 取决于手写 NEON 实现质量 |

> **后续 4.2.1/4.2.2/4.2.3 中所有「鲲鹏侧引入 `<avx2ki.h>`」的指引，在本策略下均替换为「引入 `<arm_neon.h>` 并手写 NEON 等价实现」**，且 4.2.1 中 `-lavx2ki` 链接选项不再添加。

***

### 4.2.1 添加 aarch64 全局编译选项

> **aarch64 编译选项说明**：部分选项为 **Rule** 级别（必须），部分为 **Suggestion** 级别（建议）。Rule 级别不可跳过。

| 编译选项 | 修改级别 | 作用 | 不处理的风险 |
|---------|--------|------|-----------|
| `-I /usr/local/ksl/include/ -L /usr/local/ksl/lib/ -lavx2ki -lm` | **Rule（必须，仅当报告有 `INTRINSICS_LIBRARY`/`INTRINSICS` Rule 条目且 `AVX_STRATEGY=ksl` 时）** | 链接 avx2ki.so 动态库 | 无法使用 avx2ki.h 中的 intrinsics 兼容层，编译失败 |
| 引入 `<arm_neon.h>`（NEON 开源方案） | **Rule（必须，仅当报告有 `INTRINSICS_LIBRARY`/`INTRINSICS` Rule 条目且 `AVX_STRATEGY=neon` 时）** | 使用 ARM 原生 NEON intrinsics 替代 x86 AVX | 无法编译 ARM SIMD 代码 |
| 移除 `-mavx`/`-mavx2` 等 x86 AVX 编译选项 | **Rule（必须）** | 鲲鹏平台不支持 AVX 指令集 | 编译报错，无法在鲲鹏平台构建 |
| `-fsigned-char` | Suggestion（建议） | 强制 `char` 类型为有符号 | x86 默认有符号，aarch64 默认无符号，导致字符比较结果不同 |
| `-march=armv8.5-a` | Suggestion（建议） | 指定目标鲲鹏架构版本 | 未指定时可能无法利用鲲鹏处理器指令集 |
| `-Werror=conversion` | Suggestion（建议） | 将隐式类型转换提升为错误 | 隐式类型转换可能导致运行时行为不一致 |

> **`-march` 取值规则**：默认使用 `armv8.5-a`；若编译器版本过旧或目标硬件不支持 armv8.5-a，降级为 `armv8-a`。可通过以下命令检测：

```bash
echo | gcc -march=armv8.5-a -E -dM - 2>/dev/null | grep -q "__ARM_ARCH" \
  && echo "支持 armv8.5-a" || echo "不支持，请降级为 armv8-a"
```

**按构建系统添加全局编译选项：**

**详细修改案例（Bazel `.bazelrc` / CMake `CMakeLists.txt` / Make `Makefile` 三个完整模板、全局编译选项对照表、`-march` 检测命令、执行流程、失败处置）必须读取** [references/build-system-flags.md](./references/build-system-flags.md)。本节仅给出执行摘要：

- **Bazel**：在 `.bazelrc` 的 `build:linux_aarch64` 配置段追加 `--copt` / `--cxxopt` / `--linkopt`
- **CMake**：用 `if(CMAKE_SYSTEM_PROCESSOR STREQUAL "aarch64")` 隔离，原配置含 `-mavx*` 时用 `string(REPLACE ...)` 移除
- **Make**：用 `ifeq ($(shell uname -m),aarch64)` 隔离，`$(filter-out ...)` 移除 x86 指令
- **关键策略**：
  - `AVX_STRATEGY=ksl` → 添加 `-I/usr/local/ksl/include/` 与 `-L/usr/local/ksl/lib/ -lavx2ki -lm`
  - `AVX_STRATEGY=neon` → **不添加** avx2ki 链接（NEON 头文件随工具链自带）
  - 基础兼容选项：`-fsigned-char` / `-Werror=conversion` / `-march=armv8.5-a`（不支持则降级 `armv8-a`）
- **agent 工作流**：阅读 references → 识别构建系统类型 → 按 `AVX_STRATEGY` 决定 avx2ki 处理 → 移除 x86 AVX/SSE 选项 → 添加基础兼容 → 双架构编译验证

***

### 4.2.2 处理 x86 专属头文件（`ATTRIBUTE` 类型，Rule 级别）

> **Rule（必须）**：报告中 `PortingCategory.ATTRIBUTE` 类型且 `modification_level` 为 `Rule` 的条目，建议为 `"Insert this code snippet into the x86 macro branch."`，即**必须**将 x86 专属头文件用架构宏保护。

**问题定位**：DevKit 报告给出了包含 x86 专属头文件的源文件路径和行号，直接跳转到对应行。

**详细修改案例、头文件对照表与失败处置必须读取** [references/x86-header-migration.md](./references/x86-header-migration.md)。本节仅给出执行摘要：

- **修改方法**：用架构宏将 `#include` 语句包裹，鲲鹏侧按 `AVX_STRATEGY` 引入 `<avx2ki.h>`（`ksl`）或 `<arm_neon.h>`（`neon`）
- **整体保护**：若整个源文件都是 x86 专属 SIMD，在文件顶部用 `#if defined(__x86_64__)` 整体包裹
- **常用头文件**：`<immintrin.h>` / `<emmintrin.h>` / `<xmmintrin.h>` / `<nmmintrin.h>` / `<pmmintrin.h>` / `<smmintrin.h>` / `<cpuid.h>`（详见 references 完整对照表）
- **agent 工作流**：阅读 references → 定位源文件 → 按 `AVX_STRATEGY` 二选一应用 → 双架构编译验证

***

### 4.2.3 处理 intrinsics 函数调用（`INTRINSICS`/`INTRINSICS_LIBRARY` 类型，Rule 级别）

> **Rule（必须）**：报告中 `PortingCategory.INTRINSICS` 类型条目要求使用 avx2ki.h 替代（或 sse2neon.h）；`PortingCategory.INTRINSICS_LIBRARY`（avx2ki_option）要求添加 avx2ki 编译链接选项。两者均为 Rule 级别，**必须处理**。

**问题定位**：报告给出使用了 `_mm256_*`、`_mm512_*`、`_mm_*`、`_BitScanReverse64`、`_xgetbv`、`_MM_SET_FLUSH_ZERO_MODE`、`_MM_SET_DENORMALS_ZERO_MODE` 等 x86 专属 API 的具体位置。

#### 4.2.3.1 按 AVX_STRATEGY 选择替代策略

替代方案由 4.2.0-prelude 确定的 `AVX_STRATEGY` 决定。**详细修改案例（avx2ki 兼容层代码、NEON 改写样例、常见 intrinsics 映射对照表、avx2ki 不覆盖函数的手动替换）必须读取** [references/intrinsics-migration.md](./references/intrinsics-migration.md)。本节仅给出策略摘要：

| `AVX_STRATEGY` | 推荐案例 | 改造量 |
|----------------|---------|--------|
| `ksl` | 案例 1（avx2ki 兼容层） | 最小，仅切换头文件 |
| `neon` | 案例 2（手写 NEON）或案例 3（`__builtin_clzll` 等内置） | 中，需逐个改写 `_mm*` |
| `disable` | 案例 4 策略 C（整体禁用） | 最小，仅保留 x86 路径 |

> **NEON 方案注意**：AVX 寄存器宽 256 位，NEON 寄存器宽 128 位，一条 AVX 指令通常需拆成两条 NEON 指令；`_mm256_*` 系列无直接 1:1 映射，需逐个改写（详见 references 常见 intrinsics 映射对照表）。

#### 4.2.3.2 对于 avx2ki 不覆盖的 intrinsics，使用架构宏隔离 + ARM 替代

**详细修改案例（`_BitScanReverse64` 位扫描、策略 A/B/C 完整代码模板、策略与 `AVX_STRATEGY` 对应关系）必须读取** [references/intrinsics-migration.md](./references/intrinsics-migration.md) 案例 3 与案例 4。

**策略选择速查**：
- **策略 A**（架构宏隔离 + ARM NEON 替代）— 性能不退化，推荐用于热点路径
- **策略 B**（架构宏隔离 + 标量退化）— 编码成本低，适用于非热点路径
- **策略 C**（整体禁用）— 仅适用于可选的性能优化路径，**核心功能不可用此策略**

***

### 4.2.4 处理内联汇编（`BUILTIN_ASSEMBLES` 类型，Suggestion_General 级别）

> **Suggestion（建议）**：报告中 `PortingCategory.BUILTIN_ASSEMBLES` 条目修改级别为 `Suggestion_General`，建议将 x86 特定汇编指令改为 ARM 等价指令或跨平台替代方案。

**问题定位**：报告给出含 `__asm__` / `asm volatile` 的源文件位置，以及具体的 x86 汇编指令（如 `MOV`、`CPUID`、`XCHG`、`XGETBV` 等）及其 ARM 替代建议。

**修改方法**：架构宏隔离，并为 aarch64 提供等价实现。

**常见指令**（`MOV`/`CPUID`/`XCHG`/`XGETBV`/`rdtsc`/`mfence`/`lock xadd`/`bsf`/`bsr`）的 ARM 等价指令与跨平台替代对照必须读取 [references/inline-asm-migration.md](./references/inline-asm-migration.md)。

> **详细修改模式（CPUID 案例、rdtsc 时钟周期案例、通用修改框架）必须读取** [references/inline-asm-migration.md](./references/inline-asm-migration.md)。本节仅给出执行摘要：
>
> - **修改方法**：架构宏隔离（保留 x86 实现，aarch64 侧用 ARM 指令或 GCC 内置函数替代）
> - **优先策略**：优先使用 GCC 内置函数（`__builtin_popcount` / `__builtin_ctz` / `__builtin_clz` / `__atomic_*`），编译器自动选择最优指令，无需手动区分架构
> - **agent 工作流**：阅读 references → 在对照表查找指令 → 按优先级选择替代 → 双架构编译验证

***

### 4.2.5 替换 Intel MKL 函数为 KML 或 OpenBLAS（`INVALID_CATEGORY` 类型，Rule 级别）

> **Rule（必须）**：报告中 `PortingCategory.INVALID_CATEGORY` 类型条目修改级别为 `Rule`，涉及 Intel MKL（Math Kernel Library）函数（如 `cblas_sgemm`、`cblas_dgemm`、`cblas_cgemm` 等），**必须**替换为 aarch64 平台等价的数学库函数。
>
> **替代方案由 4.2.0-prelude 确定的 `MKL_STRATEGY` 决定，二选一**：
> - `MKL_STRATEGY=kml`：使用鲲鹏数学库 KML（Kunpeng Math Library）
> - `MKL_STRATEGY=openblas`：使用开源 OpenBLAS
> - `MKL_STRATEGY=disable`：整体禁用该模块
>
> KML 与 OpenBLAS 均实现了标准 CBLAS/LAPACK 接口，函数签名与 Intel MKL 完全相同，无需修改函数调用代码本身，仅切换头文件（KML 为 `kblas.h`，OpenBLAS 为 `cblas.h`）与链接库（KML 为 `-lkblas` / `-lklapack_full -lkblas -lkservice`）；差异在于安装包与安装路径。

**问题定位**：报告给出了调用 MKL 函数的源文件路径和行号（如 `runtime_matmul_mkl.cc`、`mkl_matmul_op.cc`），以及 DevKit 的建议链接：
- KML 软件包获取：`https://www.hikunpeng.com/document/detail/en/kunpengaccel/math-lib/devg-kml/kunpengaccel_kml_16_0004.html`
- KML 迁移指南：`https://www.hikunpeng.com/document/detail/en/kunpengaccel/math-lib/migration/kunpengaccel_12_0001.html`
- OpenBLAS 获取：`https://www.openblas.net` 或通过系统包管理器安装

**`MKL_STRATEGY` 策略选择与全部子库映射规则见** [references/mkl-migration.md](./references/mkl-migration.md)。

- **Fortran 源文件**（4.1.2 普查 `FORTRAN_SOURCE_COUNT>0` 或报告条目位于 `.f`/`.f90` 等文件）：BLAS/LAPACK Fortran 接口 KML 与 MKL 完全一致，同名函数零改动，仅切换链接库；MKL 专有服务函数跨名直换（如 `mkl_free`→`free`、`mkl_get_num_threads`→`omp_get_num_threads`、`mkl_set_dynamic`→`omp_set_dynamic`）；`mkl*.fi` / `mkl*.f90` INCLUDE 语句参考报告条目 description，以 `$KML_INCLUDE` 下的 KML 头文件原型核对为准：可删除的整行删除，不可直换的按核对结果改写

#### 4.2.5.1 安装 KML（`MKL_STRATEGY=kml` 时）

> **触发条件**（须同时满足）：
> 1. DevKit 扫描报告中存在 `INVALID_CATEGORY` 类型的 **Rule** 级别条目（MKL 函数）
> 2. **`MKL_STRATEGY=kml`**（用户在阶段 2 选择鲲鹏 KML 方案）
>
> `MKL_STRATEGY=openblas` 时按包管理器安装 OpenBLAS（dnf/apt/源码编译），并校验头文件存在后跳过本节（头文件路径见 [references/mkl-migration.md](./references/mkl-migration.md)「失败处置」）；`disable` 时跳过 4.2.5 全节。

通过 AI Migration Tool 的 KML 安装命令完成下载、解压、安装及验证，命令封装了重试、完整性校验和路径持久化逻辑：

```bash
"${AI_MIGRATION_DIR}/ai-migration" source-migration install-kml --work-dir "$WORK_DIR"
```

> **命令输出**：
> - stdout 打印 `KML_ROOT=<路径>`、`KML_INCLUDE=<路径>` 与 `KML_LIB=<路径>`
> - 路径同时写入 `$WORK_DIR/reports/kml_path.txt`，供构建系统修改使用
>
> 退出码含义与 install-ksl 一致（见 4.1.1.1），仅 `6` 的验证对象为 `kblas.h`/`klapack.h`/`libkblas.so`/`libklapack_full.so`。

命令执行成功后，从 `$WORK_DIR/reports/kml_path.txt` 读取后续编译选项所需的路径并导出：

```bash
# 读取命令持久化的安装路径
source "$WORK_DIR/reports/kml_path.txt"
export KML_ROOT KML_INCLUDE KML_LIB
echo "KML_ROOT=$KML_ROOT KML_INCLUDE=$KML_INCLUDE KML_LIB=$KML_LIB"
```

> **默认安装路径**：BoostKit KML 通常安装至 `/usr/local/kml/`（库在按线程模型分的子目录，`KML_LIB` 已指向正确变体子目录），以 `kml_path.txt` 实际输出为准。

**环境与人工兜底**：

- HPCKit 渠道已安装 KML 时可跳过自动安装，直接加载环境（以 gcc 工具链为例）：`source /path-to-HPCKit/HPCKit/latest/modulefiles/kml/gcc/env/setvars.sh`，并确认三键路径可用
- 自动安装失败时的人工兜底（华为云镜像 KML 26.1.RC1，安装后三键路径与自动安装一致，`KML_ROOT=/usr/local/kml`）：

```bash
wget https://mirrors.huaweicloud.com/kunpeng/archive/HPC/KML/KML_26.1.RC1.zip
unzip KML_26.1.RC1.zip
tar -zxvf kml-26.1.RC1.aarch64.tar.gz
cp -r kml /usr/local
```

### 4.2.6 处理类型大小/字节序依赖（`type size` 类型）

**问题定位**：报告标记了依赖特定类型大小的代码，例如假设 `int` 为 32 位、`long` 为 64 位等。

**修改方法**：

```cpp
// 问题：依赖 long 的具体大小（Linux x86_64 和 aarch64 上 long 均为 64 位，但跨 OS 时不同）
long value = some_function();

// 修改为：使用 <stdint.h> 中的明确宽度类型
int64_t value = some_function();
```

字节序处理（通常 x86 和 aarch64 均为小端，跨字节序时才需要处理）：

```cpp
// 若涉及网络字节序或文件格式，使用标准函数
#include <arpa/inet.h>
uint32_t network_val = htonl(host_val);   // 主机序 → 网络序（跨平台安全）
uint32_t host_val    = ntohl(network_val); // 网络序 → 主机序
```
***

### 4.2.7 处理内存对齐假设（`memory align` 类型）

先对照 4.1.6 的确认条目、`impact_locations` 和 `cacheline_locations`。重叠的页大小和 packed 原子问题统一交 4.2.8，CacheLine 只记录位置；未与专项重叠的常规对齐条目按本节处理。

**问题定位**：报告标记了使用对齐相关 API 或假设特定对齐的代码。

**ARM 对齐规则**：ARM 架构对未对齐内存访问更为敏感（某些指令要求严格对齐），而 x86 通常容忍未对齐访问。

**修改方法**：

```cpp
// 问题：假设任意地址可以按 16 字节对齐方式访问
// x86 容忍，ARM 上未对齐的 SIMD 加载可能触发 SIGBUS

// 修改：使用带 u（unaligned）后缀的加载指令，或确保数据已对齐
#if defined(__x86_64__)
    __m128i val = _mm_loadu_si128((__m128i*)ptr);  // 允许未对齐
#elif defined(__aarch64__)
    // vld1q 允许任意对齐，vld1q 等效于 _mm_loadu_si128
    uint8x16_t val = vld1q_u8((const uint8_t*)ptr);
#endif

// 或：在分配内存时确保对齐
void* buf = aligned_alloc(16, size);  // C11 标准，x86 和 ARM 均支持
```

***

### 4.2.8 执行亲和专项改造

对于已完成常规适配的源码副本，设置 `AFFINITY_DIR="$SKILL_DIR/affinity-analysis"`，复用 [子模块入口](../affinity-analysis/SKILL.md) 的判定、分级和报告约定。按以下顺序执行：

1. **跨架构与占位实现**：重新运行 `python3 "$AFFINITY_DIR/scripts/scan_dualarch.py" --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR"`，使用默认 `reports/dualarch-workset.json`。在当前源码上复核前置误报结论，按 §5.3、§6.2 处理常规适配后剩余或新出现的 ARM 占位；保留没有可靠参考实现的待确认项。
2. **内存及数据对齐**：在当前源码上重新核对 4.1.6 的有效报告与改动位置。按 [对齐分析 §6](../affinity-analysis/references/affinity-analyze.md#6-交给后续步骤的内容) 处理符合准入的页大小和 packed 原子条目，使用 `affinity_report.py set` 回写结果（同目录已有 Markdown 报告时自动刷新）。packed 方案 B 只有逐项获得用户明确批准并经 `approve` 回写后才应用。未批准的条目保持待确认。
3. **系统调用、内存序与指针生命周期**：在前述改动后执行以下命令，按子模块 S7、M2～M4 和 §6 逐项判定 errno/返回值候选及并发内存 A/B/C 分级，只应用规则允许的修改。

   ```bash
   python3 "$AFFINITY_DIR/scripts/scan_errno.py" --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR"
   python3 "$AFFINITY_DIR/scripts/scan_memaffinity.py" --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR"
   ```

同一位置由主 agent 串行处理并复核，已有等价修改直接记录。专项发现的 `confirm`、`needs-context`、候选和未获批准项留给报告，不影响其他可处理项；会阻塞原有迁移目标的项仍按主流程处置。按子模块 §7 回写三个工作集与 `identified_issues`，本次实际修改留痕供阶段 5 验证。恢复任务时先读取已有记录和当前 diff，避免覆盖已处理的工作集或重复应用修改。

## 4.3 修改完整性验证

全部报告条目处理完毕后执行以下检查。将残留命中与 4.1.6、4.2.8 的分支证据核对，保留已确认不参与 ARM 构建的原生 x86 路径。

### 4.3.1 残留 x86 专属头文件检查

```bash
# 检查是否还有未隔离的 x86 intrinsics 头文件（过滤掉已有架构宏保护的行）
grep -rn "#include.*\(immintrin\|emmintrin\|xmmintrin\|nmmintrin\|smmintrin\|cpuid\.h\)" \
  $PROJECT_ROOT --include="*.cc" --include="*.cpp" --include="*.h" \
  | grep -v "__x86_64__\|_M_X64\|aarch64\|#if"
# 若有输出，说明仍有未保护的 include，需要继续处理
```

### 4.3.2 残留 intrinsics 调用检查

```bash
# 检查是否还有未隔离的 SIMD 类型或函数
grep -rn "_mm256_\|_mm512_\|_mm_\|__m128\|__m256\|__m512" \
  $PROJECT_ROOT --include="*.cc" --include="*.cpp" --include="*.h" \
  | grep -v "__x86_64__\|aarch64\|//.*_mm" | head -20
```

### 4.3.3 残留 MKL 专有符号检查

`mkl_malloc` 等专有扩展的分配/释放调用分属不同报告条目，容易只替换一端（漏替换会报 `undefined reference to mkl_malloc|mkl_free` 链接错误）。迁移完成后按 MKL 域路由的专有扩展速查表（入口见 [references/mkl-migration.md](./references/mkl-migration.md)）逐符号 grep 复检：

```bash
# 检查 MKL 专有扩展符号是否仍有未替换/未宏隔离的残留
grep -rnE "mkl_malloc|mkl_calloc|mkl_realloc|mkl_free|mkl_set_num_threads|mkl_get_version_string|mkl_free_buffers|mkl_mem_stat" \
  $PROJECT_ROOT --include="*.cc" --include="*.cpp" --include="*.c" --include="*.h" \
  | grep -v "__x86_64__\|_M_X64\|aarch64\|#if\|#else"
# 若有输出，说明存在未替换且未隔离的专有扩展调用：按其路由的专有扩展速查表补齐替换
# （分配端与释放端必须成对处理）；MKL_STRATEGY=disable 场景下确认残留已全部处于宏隔离内即可
# 反向核验替换引入的符号（放行/回退判定与验证要素，按其入口路由的 KML 接口使用门槛执行）：
grep -rnE "KmlAllocate|KmlCalloc|KmlFree" $PROJECT_ROOT --include="*.cc" --include="*.cpp" --include="*.c" --include="*.h"
# 有输出时逐个核对：$KML_INCLUDE 下原型存在、配对关系一致（KmlAllocate/KmlCalloc 配 KmlFree，不得与 free/aligned_alloc 交叉）
```

### 4.3.4 记录修改清单

```bash
# 将本阶段的所有修改记录到工作目录
git -C $PROJECT_ROOT diff --stat 2>/dev/null \
  >> $WORK_DIR/reports/source_changes.txt

# 最小修改原则复核：列出"删除行 > 新增行"的文件，逐一回查是否误删内容（而非迁移）
git -C $PROJECT_ROOT diff --numstat 2>/dev/null \
  | awk -F'\t' '$1 > $2 {print "WARN 内容缩减需回查:", $3}' \
  | tee -a $WORK_DIR/reports/source_changes.txt
# 有 WARN 输出时：git diff 查看对应文件，确认删除的仅为被替换行；误删内容必须恢复
```

### 4.3.5 MKL 漏识别审计（特征模式雷达，不依赖报告与规则库）

DevKit 扫描与规则库均只覆盖已知符号，存在识别盲区（vdAdd 类 Suggestion 为空条目、扫描语言参数未覆盖的文件）。对源码全量跑 MKL 特征模式 grep，与已处理条目做差集，捕获"报告与规则库均未覆盖但源码真实存在"的 MKL 内容：

```bash
# MKL 特征模式：专有函数前缀、特有类型、头文件引用、链接行、DFTI/LAPACKE/VSL 接口
# VSL 组说明：vsl\w+ 抓 vslNewStream/vsldConvNewTask1D 等流与卷积接口；v[dsi]Rng\w+ 抓 vdRngUniform 等分布生成（均无 mkl_ 前缀，报告对 VSL 覆盖最弱，故必须入雷达）
# -rEn（不带 -o）：保留整行内容，供后续 grep -v 剔除已被宏隔离/__x86_64__ 守卫的行
grep -rEn "\bmkl_[a-zA-Z_0-9]+\b|\bMKL_(INT|UINT64|LONG|Complex8|Complex16)\b|#include\s*[<\"]mkl[^>\"]*[>\"]|[-/]lmkl[a-z_]*|\bDfti[A-Z]\w+|\bLAPACKE_[a-z]\w+|\bvsl\w+|\bv[dsi]Rng\w+|\bVSL_BRNG_\w+|\bVSLStreamStatePtr\b|\bdfit\w+" \
  --include="*.c" --include="*.cc" --include="*.cpp" --include="*.cxx" \
  --include="*.h" --include="*.hpp" --include="*.f" --include="*.F" \
  --include="*.f90" --include="*.F90" \
  "$PROJECT_ROOT" | grep -v "__x86_64__\|_M_X64\|#if\|#else" \
  | tee "$WORK_DIR/reports/mkl_feature_grep.txt"
# 输出为空 → 审计通过；有输出 → 逐条比对：已被报告条目处理/已替换/已宏隔离覆盖的行剔除，剩余即为疑似漏识别
```

疑似漏识别条目按 4.1.5 步骤 5 同款降序处置（目标机头文件原型按 [references/mkl-migration.md](./references/mkl-migration.md) 路由的 KML 接口使用门槛验证 → agent 语义推理并标注复核），全部无对应则按最小修改原则宏隔离保留并记入 `no_replacement.txt`。**所有经步骤 5 处置的替换必须通过阶段 5 双架构编译验证**，编不过即回退宏隔离。

***

## 4.4 修改完成检查清单

**Rule 级别（必须完成）：**

- [ ] **4.2.0-prelude** 已读取 `user_decisions.txt` 并确定 `AVX_STRATEGY`（ksl/neon/disable）与 `MKL_STRATEGY`（kml/openblas/disable）
- [ ] **4.2.0** 按 4.2.0 触发条件执行：`AVX_STRATEGY=ksl` 时 install-ksl 成功（exit 0）且 `ksl_path.txt` 可用（`avx2ki.h`/`libavx2ki.so` 可访问）；`neon` 时 4.2.0-alt 的 NEON 工具链可用性确认完成；否则跳过
- [ ] **4.2.1（avx2ki）** 若 4.2.0 已执行（`AVX_STRATEGY=ksl`）：aarch64 编译选项中已添加 `-lavx2ki` 链接选项；若 `AVX_STRATEGY=neon` 则不添加 avx2ki 链接（NEON 无需额外库）；否则跳过
- [ ] **4.2.1** `-mavx`/`-mavx2` 等不支持选项已从 aarch64 构建中移除（Rule 必须）
- [ ] **4.2.2** 所有 `ATTRIBUTE` 类型问题（x86 专属头文件）已用架构宏保护，鲲鹏侧按 `AVX_STRATEGY` 引入 `avx2ki.h`（ksl）或 `arm_neon.h`（neon）
- [ ] **4.2.3** 所有 `INTRINSICS`/`INTRINSICS_LIBRARY` 类型问题已处理（`AVX_STRATEGY=ksl` 用 avx2ki.h 兼容层；`AVX_STRATEGY=neon` 手写 NEON 实现；或架构宏隔离 + ARM 替代）
- [ ] **4.2.5** 所有 `INVALID_CATEGORY` 类型问题（MKL 函数）已按 `MKL_STRATEGY` 替换：`kml` 切换 `kblas.h` 并链接 `-lkblas`（含 LAPACK 时 `-lklapack_full -lkblas -lkservice`）；`openblas` 替换为 OpenBLAS 并链接 `-lopenblas`
- [ ] **4.2.5.1** 按 4.2.5.1 触发条件执行：`MKL_STRATEGY=kml` 时 install-kml 成功（exit 0）且 `kml_path.txt` 可用（`kblas.h`/`libkblas.so` 可访问）；否则跳过

**Suggestion 级别（建议完成）：**

- [ ] **4.2.1** 建议编译选项已添加：`-fsigned-char`、`-march=armv8.5-a`（或降级 `armv8-a`）、`-Werror=conversion`
- [ ] **4.2.4** 所有 `BUILTIN_ASSEMBLES` 类型内联汇编已用架构宏隔离，aarch64 侧提供 ARM 等价实现或 GCC 内置函数替代

**通用完整性检查：**

- [ ] **4.2.6** 所有 `type size` 类型问题已改用明确宽度类型（`int32_t`、`int64_t` 等）
- [ ] **4.2.7** 所有 `memory align` 类型问题已排查并处理（使用 `aligned_alloc` 或带 `u` 后缀的加载指令）
- [ ] **4.1.6 / 4.2.8** 已执行亲和分析与专项改造，记录实际修改、候选及未完成原因，供阶段 5 验证
- [ ] 残留检查通过（`grep` 无遗漏的未保护 x86 头文件和 intrinsics 调用；无未替换且未隔离的 MKL 专有扩展符号残留，见 4.3.3）
- [ ] 修改清单已记录到 `$WORK_DIR/reports/source_changes.txt`
- [ ] 最小修改原则复核通过：`git diff --numstat` 无"删除行 > 新增行"告警文件（或已逐一回查确认仅删除了被替换行）；x86 代码路径与无 aarch64 对应的功能点均以宏隔离保留，未被删除
- [ ] CSV 无明确 replacement 的条目已按信息源优先级（CSV → `*_en.json` 报告 → patch → 规则库 → 步骤 5 主动发现）完成替换，无遗漏条目
- [ ] **4.3.5** MKL 漏识别审计已执行：`mkl_feature_grep.txt` 差集为空，或差集内条目已按步骤 5 处置（各处置档均已登记 `agent_free_replacements.txt`），并纳入阶段 5 双架构编译验证（编不过回退宏隔离）
- [ ] 确无对应实现的功能点已记录到 `$WORK_DIR/reports/no_replacement.txt`（含位置、类型、处置方式）；其中核心功能均已向用户确认处置方式，无 agent 自行禁用的情况

