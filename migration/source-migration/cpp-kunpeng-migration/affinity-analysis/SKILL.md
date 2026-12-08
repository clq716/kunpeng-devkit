---
name: affinity-analysis
description: 这是鲲鹏亲和性分析技能，提供 C/C++ 项目 x86 迁移到鲲鹏（aarch64）后的亲和性问题分析与修复能力：架构适配类（双架构文件 x86 分支误报治理 PORT-DUALARCH-003、ARM 分支过编译占位实现补齐 PORT-STUB-006、errno/返回值单一假设兼容处理 PORT-ERRNO-008），并发与内存类（无锁队列内存序缺失 PORT-MEMORDER-002、指针生命周期缺陷 SAFE-DOUBLEFREE-002 / SAFE-UAF-003 / SAFE-DANGLING-001），性能对齐类（页大小硬编码 PORT-PAGESIZE-001、CacheLine 大小硬编码 PORT-CACHELINE-004、packed 结构体与原子操作混用 PORT-PACKED-005）。采用确定性脚本采集事实、AI 完成语义判定的方式，含 A/B/C 分级自动修复边界。在用户提及亲和性分析、亲和问题排查、双架构兼容、占位实现补齐、errno 兼容、页大小/CacheLine 硬编码检查等场景下触发。适用于需要将 C/C++ 项目适配到鲲鹏平台、或实现 x86 与鲲鹏双架构兼容的场景，可独立触发完成闭环，也可作为 cpp-kunpeng-migration 流水线的规则增强步骤接入。不适用于与 C/C++ 源码迁移无关的项目或非鲲鹏平台迁移。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# 鲲鹏亲和性分析（affinity-analysis）

## 1. 定位与能力范围

本 Skill 是"规则增强分析 + 验证"的同一子 Skill，含三组能力与一套验证资产：

| 组 | 规则 ID | 能力 | 详见 |
|---|---|---|---|
| 架构适配 | PORT-DUALARCH-003 | 双架构文件 x86 分支误报治理（drop / misreport / rewrite / confirm） | §5.1~5.2、§6.1 |
| 架构适配 | PORT-STUB-006 | ARM 分支过编译占位实现补齐（B1/B2/B3/B4） | §5.3、§6.2 |
| 架构适配 | PORT-ERRNO-008 | errno/返回值单一假设兼容（单一 errno 判断点 + 等价组） | §5.4、§6.3 |
| 并发内存 | PORT-MEMORDER-002 | 无锁队列发布/观察同步缺失 | §5.5、§6.4 |
| 并发内存 | SAFE-DOUBLEFREE-002 / SAFE-UAF-003 / SAFE-DANGLING-001 | 双重释放 / 释放后使用 / 持久句柄残留 | §5.6、§6.5 |
| 性能对齐 | PORT-PAGESIZE-001 | 页大小硬编码（4096/0x1000/4095 掩码用于 mmap 等） | [references/affinity-analyze.md](references/affinity-analyze.md)、[references/r1-pagesize.md](references/r1-pagesize.md) |
| 性能对齐 | PORT-CACHELINE-004 | CacheLine 大小硬编码（64/128 用于 alignas、填充、步长；只出位置清单） | [references/r2-cacheline.md](references/r2-cacheline.md) |
| 性能对齐 | PORT-PACKED-005 | packed 结构体与原子操作混用（方案 A 自动改 / 方案 B 待用户批准） | [references/r3-packed-atomic.md](references/r3-packed-atomic.md) |

性能对齐组与前两组同级整合：组内执行流程见 [references/affinity-analyze.md](references/affinity-analyze.md)，细则见 [references/](references/affinity-analyze.md) 下 r1/r2/r3 三份文档，脚本并入 [scripts/](scripts/)，报告 Schema 与模板在 [assets/](assets/affinity-report-schema.json)。可独立执行，也可按其设计作为 `cpp-kunpeng-migration` 阶段 4.1.5 的专项步骤接入（接线改动暂缓，补丁见工作区 `affinity-validation/cpp-integration-pending.patch`）。

- **职责边界**：ai-migration 命令行负责常规扫描（`porting src-mig`）与报告汇总；本 Skill 负责上述十条规则的语义判定、修复与验证，结论回写 `devkit_summary.json`（性能对齐组另写 `$AA_DIR/affinity_report.json`）。
- **触发方式**：
  - **独立触发（当前唯一方式）**：用户给出代码库路径与工作目录，完成对应轨道全流程闭环；
  - **流水线接入（预留，暂未接线）**：设计上可作为 `cpp-kunpeng-migration` 阶段 4 的规则增强子步骤，当前**未修改 cpp-kunpeng-migration 的任何内容**。
- **前置条件（硬性）**：PORT-STUB-006 必须在应用过 `src-mig` 常规适配 patch 之后排查。

## 2. 核心原则

- **脚本管证据与结构，AI 管语义决策**：架构适配轨道（PORT-DUALARCH-003 / PORT-STUB-006 / PORT-ERRNO-008）的脚本只采集结构事实、按结构特征预分类，**不输出 decision / severity / message / 建议文案**（`preclassify.py` 自检，出现即报错）；判定、级别、客户文案全部由 AI 写入 `decisions.json`，`check_done.py` 只做机械核对，不做语义判定。预分类的作用是让 AI 读工作单（约事实文件 2% 的体量）而不是整份事实文件。
- **AI 写入边界（并发内存轨道 DSL）**：AI 可回写 `items[].decision`；可追加 `origin: "ai-semantic"` 的 `items[]`，用于脚本未覆盖但语义分析确认的问题（须含 rule/file/line/tier/decision/note，且不得与 scanner 项重复）；可写 `identified_issues`；可修改源码副本。不得修改或删除 `origin: "scanner"` 项的字段，不得改写分类 JSON 结构。上下文不足时只允许限行 `fallback_read`（±2 行），禁止整树扫描。
- **证据强度**：`drop`/`misreport`/`no-change` 这类"不产出修改"的结论必须有证据链支撑（§5.2）；仅主观判断不得关闭，回退保守。
- **A/B/C 分级**（并发内存组）：A 档自动修并验证；B 档只出候选方案 + 假设 + 影响 + 验证计划；C 档输出 needs_context、禁止猜测。详见 [references/memory-affinity.md](references/memory-affinity.md) §1。
- **保守回退**：构建配置无法解析时不排除文件、不关闭无证据命中；线程角色/所有权未知时不改内存序或生命周期。
- **双架构兼容**：改写通过 `#if defined(__aarch64__)` / `#elif` 或构建系统 `select()` 区隔，不删除原有 x86 实现。
- **禁止掩盖**：不得用统一 `seq_cst` 替换全部 relaxed；不得只插 fence 不建发布/观察关系；不得把 MPMC 改 SPSC；不得机械置空 `free` 后的所有指针；不得改变返回值、校验和、队列顺序保证。
- **正确实现不误改**：验证资产中的正确对照（Boost.Lockfree、Folly 队列、`AuditChannel`、zlib 清理等）必须保持 0 修改。
- **源码副本隔离**：修改只落在 `$WORK_DIR/source` 副本上。
- **留痕**：用户确认与 AI 修复分别留痕 `user_decisions.txt` / `fix_history.txt`。
- **安全**：外部参数白名单校验、引号包裹；文件访问仅限 `--project-root` / `--work-dir` 之下，路径不得含 `..`。
- **性能/ReDOS**：线性简单正则（无嵌套量词）；函数体用括号深度计数；行级一次遍历；AI 读取限行。

## 3. 执行流程

### 3.1 架构适配轨道（S1~S9）

```text
S1 环境准备：建 $WORK_DIR/{source,facts,reports}，拷贝源码副本（只改副本）
S2 事实采集（只读，跑在原始工程 $PROJECT_ROOT 上，不产出任何结论）：
   python3 scripts/build_refs.py   --project-root $PROJECT_ROOT --out $WORK_DIR/facts/build-refs.json
   python3 scripts/collect_arch.py  --project-root $PROJECT_ROOT --out $WORK_DIR/facts/arch-facts.json
   python3 scripts/collect_errno.py --project-root $PROJECT_ROOT --out $WORK_DIR/facts/errno-facts.json
S3 常规扫描与适配（前置）：ai-migration porting src-mig -r csv，Rule 项修复；DevKit 不可用时跳过并留痕
S4 预分类（脚本只打结构提示，不出决策）：
   python3 scripts/preclassify.py --arch-facts ... --errno-facts ... --build-refs ...
       --out-hints $WORK_DIR/facts/hints.json --out-worklist $WORK_DIR/facts/worklist.md
S5 AI 判定：按 worklist.md 的“规则 × 提示”分组逐条判定，写 $WORK_DIR/decisions.json；
   需要看源码时按 文件:行号 限行读取，不整树扫描；mention_only 列表扫一眼，确有单一假设的补 ai-semantic 项
S6 双架构分支与占位实现处理（PORT-DUALARCH-003 / PORT-STUB-006）：rewrite 改副本（x86 实现保留）；suggest / confirm 只报不改；confirm 用交互式提问
S7 errno 单一假设处理（PORT-ERRNO-008）：auto-fix 仅限同一判断点合并等价组伙伴；等价组之外或会改业务语义的 confirm / suggest
S8 修改后编译与行为验证（对照迁移前行为，x86 侧原有功能不能消失）
S9 核对：python3 scripts/check_done.py --project-root $WORK_DIR/source --decisions $WORK_DIR/decisions.json
       --out-dir $WORK_DIR/reports/arch-adaptation [--devkit-summary $WORK_DIR/reports/devkit_summary.json]
```

S4→S9 是一个闭环：`check_done.py` 会针对**修改后的副本**重新采集事实，修复后新出现的候选没有 decision、声称已修复但源码里不成立、confirm 未经用户确认，都会被拦截（exit 1）。未收敛就回到 S5 补判定 / S6 修改，直到 exit 0。旧版 `scan_dualarch.py` / `scan_errno.py`（脚本直接给 `suggested_decision` 与修复模板）已删除，不要再找这两个脚本。

### 3.2 并发内存轨道（M1~M6）

```text
M1 基线与范围：确定待分析文件、线程模型、构建方式；记录 ARM / x86 环境可用性
M2 候选检测：python3 scripts/scan_memaffinity.py --project-root $PROJECT_ROOT --work-dir $WORK_DIR
   → memory-workset.json（relaxed 索引位置、多释放路径、释放后使用、清理未置空）
M3 analyze：确认线程角色（生产者/消费者/单线程）、发布-观察关系、所有权链、别名
   → 回写 tier（A/B/C）；C 档列出所需信息，禁止猜测
M4 plan/fix：A 档在副本内修复；B 档只输出候选方案；C 档 needs_context；正确实现 no-change
M5 verify：内存序按 §8.1 真实并发校验；生命周期按 §8.2 ASan；每次应用后重跑受影响测试，
   出现回归回滚该修改并降级为候选
M6 记录与收敛：fix_history.txt + finalize.py 统一校验（auto-fix 仅限 A 档）
```

**用户确认环节**：PORT-DUALARCH-003 / PORT-STUB-006 需要改写但没有参考实现、PORT-ERRNO-008 等价组之外的 errno 该不该合并、M3 进入 C 档、P3 的 packed 结构体方案 B（PORT-PACKED-005）。必须用交互式提问工具（阻塞、结构化选项），逐项留痕 `$WORK_DIR/reports/user_decisions.txt`（架构适配三项规则的 confirm 项另在 `decisions.json` 写 `resolved: true`；packed 结构体方案 B 另经 `affinity_report.py approve/reject` 回写报告）。

### 3.3 性能对齐轨道（P1~P5）

性能对齐组的完整流程、判据与失败处理以 [references/affinity-analyze.md](references/affinity-analyze.md) 为准，此处仅列骨架：

```text
P1 前置：确定 PROJECT_ROOT / WORK_DIR（AA_DIR），$SKILL_DIR 即本 Skill 根目录（scripts/、assets/、references/ 与另两组共用同级）
P2 候选收集：bash $SKILL_DIR/scripts/collect_candidates.sh
   → 输出各专项的候选位置统计（PORT-PAGESIZE-001 / PORT-CACHELINE-004 / PORT-PACKED-005），文件读取受限、只输出统计不产出文件
P3 逐专项判定：按 r1-pagesize / r2-cacheline / r3-packed-atomic 细则
   → PORT-PAGESIZE-001 按情形表定 auto_modifiable；PORT-CACHELINE-004 只标 confirmed（必须带 cacheline_locations）；
     PORT-PACKED-005 判定方案 A（自动可改）/方案 B（需用户批准）
P4 生成报告：按 assets/affinity-report-schema.json 写 AA_DIR/affinity_report.json
   → python3 scripts/affinity_report.py check（Schema 与脚本双重校验）
   → python3 scripts/affinity_report.py md（从 JSON 渲染 AA_DIR/affinity_report.md，禁止与 JSON 状态脱节）
P5 摘要与回写：affinity_report.py summary 输出一行 JSON 摘要；
   修改动作（页大小替换、PORT-PACKED-005 方案 A 与已批准的方案 B）执行后用 affinity_report.py set 回写（自动同步刷新 .md），
   方案 B 经 approve/reject 由用户表态
```

本轨道**只读源码、不改 PROJECT_ROOT 任何文件**；所有修改等待判定与批准后按 §6.6 策略执行。任一专项失败按入口文档 §5 记 `partial`/`failed`，不影响其他轨道。

## 4. 命令行接口

| 脚本 | 命令 | 输出 | 退出码 |
|---|---|---|---|
| build_refs.py | `python3 scripts/build_refs.py --project-root <DIR> [--out <FILE>]` | `facts/build-refs.json`：哪条构建规则、在哪一行、什么条件下引用了哪些源文件（不给“是否纳入 ARM 构建”的结论） | 0 成功；1 参数错误 |
| collect_arch.py | `python3 scripts/collect_arch.py --project-root <DIR> [--out <FILE>]` | `facts/arch-facts.json`：PORT-DUALARCH-003 / PORT-STUB-006 候选（kind = file / stub / branch）的条件原文、代码行数、函数体形态、占位标记、兄弟分支、构建引用 | 0 成功；1 参数错误 |
| collect_errno.py | `python3 scripts/collect_errno.py --project-root <DIR> [--out <FILE>]` | `facts/errno-facts.json`：PORT-ERRNO-008 候选函数的判断式原文、E* 符号、数值比较、switch 与 default；另有 `mention_only` | 0 成功；1 参数错误 |
| preclassify.py | `python3 scripts/preclassify.py --arch-facts A.json --errno-facts E.json [--build-refs B.json] --out-hints H.json --out-worklist W.md [--compare decisions.json]` | `facts/hints.json`、`facts/worklist.md`（结构提示，不含决策）；`--compare` 打印 hint × decision 对照表 | 0 成功；输出含决策字段即报错 |
| check_done.py | `python3 scripts/check_done.py --project-root <副本> --decisions decisions.json --out-dir <DIR> [--devkit-summary <FILE>]` | `<out-dir>/fix_list.md`、`summary.json`；可选回写 `devkit_summary.json` 的 categories | 0 收敛；1 未收敛（缺判定 / 取值违规 / 声称的修复在源码里不成立 / confirm 未确认） |
| scan_memaffinity.py | `python3 scripts/scan_memaffinity.py --project-root <DIR> --work-dir <DIR> [--out <FILE>]` | `reports/memory-workset.json` | 0 成功；1 参数错误 |
| finalize.py | `python3 scripts/finalize.py --work-dir <DIR>` | `reports/memory_fix_list.txt`、更新 `devkit_summary.json` 与 status（同目录存在旧版 dualarch / errno workset 时一并校验） | 0 收敛通过；1 未判定或校验失败 |
| scripts/collect_candidates.sh | `bash scripts/collect_candidates.sh <PROJECT_ROOT> <workdir>` | stdout 一行 JSON 候选统计（不产出文件） | 0 成功；2 用法错误 |
| scripts/affinity_report.py | `python3 scripts/affinity_report.py check\|md\|summary\|set\|approve\|reject <report.json> [...]` | 报告校验（含 MD/JSON 一致性）/ 人读报告渲染 / 摘要 / 状态回写 | 0 正常；1 违规或不一致；2 不可读；3 不存在 |

三个采集脚本与 `preclassify.py` 各输出一行 JSON 统计到 stdout（`--out` 省略时事实 JSON 直接写 stdout）；`check_done.py` 输出 `converged` 与 counters。性能对齐组脚本的具体用法与约束见 [references/affinity-analyze.md](references/affinity-analyze.md)。

## 5. 检测规则（架构适配与并发内存组）

### 5.1 条件编译分支分类

行级匹配（剥离注释/字符串后）：`^\s*#\s*(if|elif|ifdef|ifndef|define)\b`。

| 类别 | 宏集合（大小写敏感） |
|---|---|
| x86 | `__x86_64__`, `__i386__`, `_M_X64`, `_M_IX86`, `i686`, `amd64`, `x86_64` |
| ARM | `__aarch64__`, `__arm__`, `arm64`, `__ARM_NEON(__)`, `__ARM_FEATURE_*`, `__ARM_ARCH*` |

仅识别编译器预定义架构/ISA 宏；`USE_NEON`、`ENABLE_ARM_SIMD`、`TARGET_SIMD_X86` 等自定义开关不计为架构分支。`!(...)` 整组否定（如 `#if !(defined(__aarch64__) || defined(_M_ARM64))`）是排除性守卫，先掩码再判定，不得记为正向 ARM/x86 分支。

兜底信号：源码无架构宏、但在 include guard 之外顶层 `#include <immintrin.h|x86intrin.h|emmintrin.h|...>` 的文件，视为 x86 intrinsic 实现（证据 `include:x86-intrinsics@Lxx` + `macro:none`）。x86/avx/sse 路径目录、含 `simde`/`sse2neon`/`neon_sse`/`arm_neon.h` 映射头的文件不触发该兜底。

分类：`dual-arch` / `x86-only` / `arm-only` / `none`（无架构宏，仅做场景 B 扫描）。

### 5.2 构建路径证据（优先级递减）

| 优先级 | 证据源 | 判定 |
|---|---|---|
| 1 | Bazel `BUILD`/`BUILD.bazel`/`*.bzl`/`.bazelrc` | `select()` 的 ARM key 文件 → in_arm；同 select 其余 key → not_in_arm；`glob()`/`srcs` 无条件引用 → in_arm；`excludes` → not_in_arm |
| 2 | CMake / Make / Blade | CMake `CMAKE_SYSTEM_PROCESSOR` 守卫、Make `ifeq ($(shell uname -m),aarch64)`；无守卫引用 → in_arm；x86 守卫内 → not_in_arm；Blade `if_else(cond, arm_list, other_list)` 按 ARCH 分支，其余 `srcs` 无条件 in_arm |
| 3 | 条件编译宏组合 | dual-arch / arm-only 且无排除证据 → in_arm |
| 4 | 排除规则 | `.gitignore` / `.bazelignore` / 构建 `exclude` → not_in_arm（AI 据此判 `drop`） |

显式排除/分支证据 > 构建引用 > 宏组合推断。解析为启发式，`build_evidence` 记录来源；AI 复核只允许限行 fallback_read。`drop`/`misreport` 必须有已解析证据链，否则回退 `confirm`。

`BUILD` 同时用于 Bazel 与 Blade：文件含 `if_else`/`env.get` 或祖先目录存在 `BLADE_ROOT` 时按 Blade 解析，否则按 Bazel 解析。Blade 分支证据记为 `blade:if_else@<BUILD>`，Bazel 记为 `bazel:select@<BUILD>`，不得把 Blade 工程误标为 Bazel。

已知边界：源码级判定以文件内预处理器架构宏为主，顶层 x86 intrinsics 头包含为兜底。若实现文件既不写架构宏、也不直接包含 x86 intrinsics 头（例如仅包含一个内部包装头，由该包装头间接引入），则不会被单独命中；vendored 第三方、测试/基准/示例代码由 AI 判 `skip` 并写明依据，不计入迁移阻塞。遇到 0 命中的 x86 专用工程应结合构建错误与 `build_refs.json` 的 `unreferenced_files` 复核，不能仅凭 0 命中判定无需迁移。

### 5.3 场景 B 不可用代码形态（PORT-STUB-006）

函数体捕获用括号深度计数（跳过 `#` 指令行），不用嵌套正则。`collect_arch.py` 对每个函数记录函数体形态、return 语句、语句数、附近占位标记（`TODO/FIXME/XXX/HACK/stub/placeholder/unimplemented/not implemented`）、所在条件分支与同名符号在别处的形态。进候选的条件（任一）：函数体为常量 return / 空且带占位标记（**不要求标记带架构词**）；函数位于 ARM / `#else` 条件分支内并带标记；函数内有常量 return / 空的条件分支。ARM 分支体为空另出 `branch` 候选。

| # | 形态 | 判定 |
|---|---|---|
| B1 | 常量返回 | 函数体全部语句为 `return (0\|0L\|0LL\|-1\|-1L\|-1LL\|NULL\|nullptr\|false\|true);` |
| B2 | 空实现 | 函数体为空 |
| B3 | 注释占位 | 邻近 400 字符含 `TODO/FIXME/XXX/not implemented/N/A/stub`，且函数体为 B1/B2 平凡体 |
| B4 | 空 ARM 分支 | `#if/#elif __aarch64__` 分支体内无任何非预处理语句（仅空行或 `#include/#define` 视为非空）；带 `TODO/FIXME/...` 占位注释记 `placeholder`，带其他说明性注释视为有意空分支不上报 |

形态是事实描述，不是判定：B1/B2/B3 记在函数级 `stub` 候选上，B4 是分支级 `branch` 候选（`line` 为 `#elif` / `#else` 行号），两者独立上报、不去重，由 AI 决定哪些需要处理。

口径：无架构标记的 TODO/FIXME 占位、未标 ARM 的 `#else` 占位同样先报出并给修改建议（`suggest`），不做实际修改。x86 侧不能只剩常量 return / 空——项目由 x86 迁移而来，x86 侧不可能没有功能；`rewrite` 之后 x86 侧仍是占位会被 `check_done.py` 拦截。纯编译开关 / 有意空分支由 AI 判 `skip` 并写明依据，脚本不替 AI 关闭候选。

### 5.4 errno 候选点与等价组（PORT-ERRNO-008）

统计前剥离注释与字符串。候选门槛：函数内有 if / else if / while / switch 的判断式提到 errno 别名或 `data/errno_names.json` 里的标准 errno 符号（含 `前缀_标准名` 形式的项目别名，如 `MP_EINVAL`）。只出现过 E 开头符号或 errno 的函数列入 `mention_only`，不要求逐条判定，但不会隐藏。判断点只认一种 errno 就是强候选——需要扩宽识别范围，不能因为“函数里已经有多个分支”就放过。

| 组名 | 错误码 | 典型系统调用 |
|---|---|---|
| perm | `EACCES` ↔ `EPERM` | `open`, `access`, `chmod`, `bind`, `ioctl` |
| again | `EAGAIN` ↔ `EWOULDBLOCK` | `read`, `write`, `accept`, `recv`, `send` |
| path | `ENOENT` ↔ `ENOTDIR` | `open`, `stat`, `access` |
| space | `ENOSPC` ↔ `EDQUOT` | `write`, `mkdir`, `ftruncate` |

等价组与同值组是数据，维护在 `scripts/data/errno_groups.json`（改表即可调整口径；`preclassify.py` / `check_done.py` / `finalize.py` 共用同一份）。`again` 组在 glibc/Linux 上两值相同，缺伙伴只告警不拦截。`check_done.py` 的核对范围是**候选所在函数体**（括号深度定位，容纳 `#if/#endif` 与跨多行的 `switch/default`），只在剥离注释/字符串后的代码区按词边界匹配 errno，并下沉到语句级：同函数内每个带 `==`/`!=` 的判断点（if / else if / 三元 / 返回值判断）都要合并，只修一处会漏掉伙伴 errno。注释里提到等价 errno 不能作为“已修复”证据。

### 5.5 内存序（PORT-MEMORDER-002）

识别"索引对 + 槽位数组"形状的队列：发布方写槽位后 store 索引，观察方 load 对端索引后读槽位。正确关系：发布 store `release`、观察 load `acquire`、本线程自身索引 `relaxed`、纯统计 relaxed。

判定缺陷需同时满足：SPSC 双线程角色明确；两条同步链至少一条缺 release/acquire；缺失位置直接承担 payload 发布或对端观察。脚本 tier 为**单文件启发式**：文件内已有 release/acquire 时只出 B 档候选（relaxed 可能仅用于本线程索引）；跨文件封装（如 `Cursor` + `Channel`）由 AI 结合调用关系升级。

`volatile` 索引 + 槽位数组（尺寸可为数字或宏/标识符）+ `__sync_*`/`__atomic_*`/CAS 但无 `atomic`/`memory_order` 的队列同样纳入候选，脚本给 tier C：volatile 不构成发布/观察同步，线程角色未知时禁止按关键字改序。完整判据、不误改清单与修复模板见 [references/memory-affinity.md](references/memory-affinity.md) §2。

### 5.6 指针生命周期（SAFE-*）

| 规则 | 判据 |
|---|---|
| SAFE-DOUBLEFREE-002 | 同一函数内同一指针 ≥2 条可达释放路径（提前退出 + goto cleanup 同时释放） |
| SAFE-UAF-003 | 释放后同一指针或别名仍被读取/解引用/传递 |
| SAFE-DANGLING-001 | `close/destroy/drop` 释放成员后未置空，调用方仍以非空判断再次清理 |

释放点含 `free` / `delete` / `delete[]` 及 `*_drop|*_free|*_destroy|*_release|*_close` 封装。不误改清单（RAII、move、互斥分支、RCU 延迟回收、`longjmp` 协议）见 [references/memory-affinity.md](references/memory-affinity.md) §3。

## 6. 决策与修复策略

### 6.1 场景 A 决策矩阵

| 情形 | decision | severity | 输出 |
|---|---|---|---|
| 纳入 ARM 构建且已有 ARM 实现，x86 分支在 ARM 构建下本就不编译 | `misreport` | ≤ info | x86 分支标 `info`，不产出修改建议；文案参考「x86-only 历史代码，请确认构建未纳入」 |
| 纯 x86-only 代码且被 ARM 构建编入，能生成对等实现 | `rewrite` | ≥ high | 副本里新增 `#if __aarch64__` 实现，x86 实现原样保留；`verify.arm_branch_with_code=true` |
| 同上，但没有参考实现 / 无法确定对等语义 | `suggest`（或 `confirm`） | ≥ high | 只报出并给修改建议，不改源码；`confirm` 须经用户确认后 `resolved: true` |
| 构建证据表明未纳入 ARM 构建（x86 专用目录、`select()` 另一侧、`exclude`） | `drop` | ≤ info | 整条不报，依据写进 note |
| 构建配置无法解析 | `confirm` | ≥ high | 保守，不主动改写 x86 分支 |

`drop` / `misreport` 必须有已解析证据链（`build_refs.py` 的引用记录 + 分支原文），否则回退 `confirm`。PORT-DUALARCH-003 的“最多标 `info`”针对的是误报治理（文件已有非空 ARM 实现，x86 分支不计入待迁移量）；真会被 ARM 构建编入的 x86-only 代码不是误报，按 `data/rule_policy.json` 标 `high`。

### 6.2 场景 B 补齐流程

1. 提取调用方契约（返回语义、错误语义、应有功能）；
2. 找参考实现：同文件 `#else`/`#elif __x86_64__` > 同模块同名符号 / 同 API 族；
3. 生成 ARM64 对等实现并保留契约；无参考则 `suggest` / `confirm` 标 `high` 交用户；
4. 纯编译开关 / 有意空操作保留占位判 `skip`，依据写 note。

无架构标记的 TODO、未标 ARM 的 `#else` 占位：先报（`suggest`，`high`）并给修改建议，不做实际修改。补齐时不得把 x86 侧改成常量 return / 空来“对齐”。

### 6.3 errno 修复策略

| 情形 | 处理 |
|---|---|
| 判断点只认一种 errno，且该 errno 属于等价组 | `auto-fix`：在**同一判断点**合并组内伙伴，如 `if (errno == EACCES \|\| errno == EPERM) return PERM_DENIED;`；`verify.symbols_present` 列出全部成员 |
| switch 只有一个 case | 同组 case 分组；加了 `default` 兜底才声明 `verify.default_present=true` |
| errno 不在等价组，或合并会改变业务语义 | `confirm` / `suggest`：只报不改，交用户确认 |
| 返回值判断与 errno 无关（如 `rc == -1` 的通用失败） | `skip`，note 写明为什么不是单一假设 |

`auto-fix` 只允许“同一判断点、同一等价组”的合并；其它一切扩宽都走 `confirm` / `suggest`。同函数内其余判断点（if / else if / 三元 / 返回值判断）也要一起合并；确实需要区别处理的，写 `verify.group_exceptions`（`{成员或组名: 原因}`），否则 `check_done.py` 按语句级核对拦截。

### 6.4 内存序修复策略

| 档 | 处理 |
|---|---|
| A | SPSC 角色明确：发布 store 改 `release`，观察 load 改 `acquire`，本线程索引保持 `relaxed`；C11 保持 `atomic_*_explicit` 语法 |
| B | 复杂封装/多生产者协议：出证据化候选（关系图、建议改点、假设、TSan/并发验证计划），不自动应用 |
| C | 线程角色未知：`needs-context`，列出需补充的契约信息 |
| no-change | 已正确同步/纯统计/锁内使用/单线程 |

### 6.5 生命周期修复策略

| 场景 | 修复 |
|---|---|
| goto cleanup 重复释放 | 提前释放后置空：`blob_drop(blob); blob = NULL; goto done;` |
| 别名 UAF | 先取值再释放：`int v = checksum(view,16); blob_drop(owner); owner=NULL; return v;` |
| 持久句柄 | `free(s->buffer); s->buffer = NULL;` |
| new[]/delete[] | `delete[] data; data = nullptr; result = 5;` |

修复必须保留返回值、payload 校验、正常/提前退出路径与可观测行为；B 档不改代码，只出方案。

### 6.6 性能对齐组判定与修复边界

| 专项 | 判定 | 修改边界 |
|---|---|---|
| PORT-PAGESIZE-001 页大小 | 按用途逐条判 confirmed/suspect/excluded；按 r1 细则情形表定 `auto_modifiable` | 替换为 `sysconf(_SC_PAGESIZE)`/`getpagesize()`；掩码/对齐运算改用 `(v + mask) & ~mask` 通用式；含义非页大小时 excluded |
| PORT-CACHELINE-004 CacheLine | 只标 confirmed（必须带 ≥1 处 `cacheline_locations`），**不得标记可修改** | 不出补丁、不给 64→128 的建议；位置清单交目标机验证后由用户处理 |
| PORT-PACKED-005 packed+原子 | 方案 A（去 packed 恢复自然对齐，自动可改）或方案 B（保留 packed，改 C11 `_Atomic`，需用户批准） | 方案 A 自动修改后须通过编译与复扫；方案 B 未经 `approve` 不得动源码、不得标记 applied |

完整情形表、禁止替代方案（不得用 memcpy/普通赋值替代原子操作）与失败处理见 [references/affinity-analyze.md](references/affinity-analyze.md) 与 [references/](references/affinity-analyze.md) 下 r1~r3 细则。本组修改留痕走 `affinity_report.py set` 回写报告，不写 fix_history.txt。

## 7. 数据约定：事实文件、decisions.json 与并发内存工作集

### 7.1 事实文件（脚本产出，AI 只读）

| 文件 | 产出者 | 内容 |
|---|---|---|
| `facts/build-refs.json` | build_refs.py | 每条构建引用：源文件、构建脚本、行号、机制（`bazel:select` / `bazel:glob` / `blade:if_else` / `cmake:*` / `make:*` / `ignore`）、条件原文、由条件提取的架构提示；`referenced_files` / `unreferenced_files` |
| `facts/arch-facts.json` | collect_arch.py | `candidates[]`，`kind` 为 `file`（含 x86 分支 / x86 intrinsic 头 / ARM 帧另一侧的文件）、`stub`（函数级占位）、`branch`（空 ARM 分支）；每条带 `id`、条件原文、`code_lines`、`body_shape`、`markers`、`siblings`、`build_refs`、`placeholder_branches` |
| `facts/errno-facts.json` | collect_errno.py | `candidates[]`：`sites[]`（判断式原文、`errnos`、`errno_in_cond`、`num_cmps`、是否含 `&&`/`\|\|`）、`switches[]`（case 标签、`has_default`）、`errnos_in_function`、函数源码片段；`mention_only[]` |
| `facts/hints.json`、`facts/worklist.md` | preclassify.py | 按“规则 × 提示”分组的候选清单，每组附一句“AI 需确认”的问题和逐条事实摘要 |

候选 id 用“路径 + 函数名 / 条件原文”定位，修复后行号变化不影响匹配：

| 规则 | id 形式 | 示例 |
|---|---|---|
| PORT-DUALARCH-003 | `file:<相对路径>` | `file:src/coctx/coctx.cpp` |
| PORT-STUB-006 | `stub:<相对路径>:<函数名>`（函数级）/ `branch:<相对路径>:f<帧号>b<序号>`（分支级） | `stub:src/rdtsc.cpp:read_tsc` |
| PORT-ERRNO-008 | `errno:<相对路径>:<函数名>` | `errno:src/disk.cpp:stat_size` |

### 7.2 decisions.json（AI 写入）

顶层 `{"items": [...]}`，当前源码的每个候选都必须有一条，缺一条即不收敛。

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` | 是 | 候选 id |
| `rule` | 是 | `PORT-DUALARCH-003` / `PORT-STUB-006` / `PORT-ERRNO-008`，须与候选 kind 对应 |
| `decision` | 是 | PORT-DUALARCH-003：`rewrite` / `confirm` / `misreport` / `drop` / `skip` / `suggest`；PORT-STUB-006：`rewrite` / `confirm` / `skip` / `suggest`；PORT-ERRNO-008：`auto-fix` / `confirm` / `skip` / `suggest` |
| `severity` | 是 | `high` / `medium` / `low` / `info`；下限与上限见 `scripts/data/rule_policy.json`（PORT-DUALARCH-003 的 `rewrite`/`confirm`/`suggest` ≥ high，`misreport`/`drop` ≤ info；PORT-STUB-006 的 `rewrite`/`confirm`/`suggest` ≥ high；PORT-ERRNO-008 未规定） |
| `message` | 非 `skip` 必填 | 客户文案：第 N 行 + 事实 + 后果 + 建议 |
| `note` | 是 | 判定依据（事实链），不写主观结论 |
| `resolved` | `confirm` 必填 | 用户已确认则为 `true`，否则不收敛 |
| `verify` | 改了源码必填 | 声明“改成了什么”，供 `check_done.py` 回查源码（见下表） |
| `origin` / `file` / `func_key` / `line` | ai-semantic 项必填 | 脚本未覆盖、AI 语义确认的问题；`origin: "ai-semantic"` |

`verify` 字段：

| 规则 / decision | 字段 | `check_done.py` 的核对 |
|---|---|---|
| PORT-DUALARCH-003 `rewrite` | `arm_branch_with_code: true` | 当前文件有带实现的 ARM 分支（或 x86 帧的 `#else` 侧有实现）；x86 侧仍是占位 → 不收敛 |
| PORT-STUB-006 `rewrite`（函数） | 不需要 | 按函数名回查：函数体不再是常量 return / 空，且函数内没有占位分支 |
| PORT-STUB-006 `rewrite`（分支） | `branch_kind`、`cond`（候选结构已变时用） | 该条件分支不再为空 |
| PORT-ERRNO-008 `auto-fix` / `confirm` | `symbols_present: [..]`、可选 `default_present`、可选 `group_exceptions: {成员或组名: 原因}` | 声明的符号都在当前函数代码里（剥注释/字符串）；声明有 `default` 就真有；等价组伙伴缺失须有例外说明；语句级没有只含一个成员的判断点 |

### 7.3 memory-workset.json（并发内存轨道）

| 字段 | 说明 |
|---|---|
| `kind` | `memorder` / `safety` |
| `rule` | PORT-MEMORDER-002 / SAFE-DOUBLEFREE-002 / SAFE-UAF-003 / SAFE-DANGLING-001 |
| `file` / `line` / `func` / `code` | 位置、函数与命中代码 |
| `symbol` / `op` / `lang` / `spsc_shaped` / `file_has_release_acquire` | 内存序：原子量、操作、C/C++、是否队列形状、文件是否已有同步 |
| `var` / `aliases` / `release_paths` / `goto_cleanup` | 生命周期：指针、别名、释放路径数、是否有 goto cleanup |
| `tier` | `A` / `B` / `C` |
| `suggested_decision` / `decision` / `severity` / `note` | 建议 / AI 结论 / 级别 / 依据 |

decision 枚举：`auto-fix`（仅 A 档）/ `candidate`（B 档）/ `needs-context`（C 档）/ `no-change`（正确实现）。

### 7.4 identified_issues 记录格式（并发内存轨道）

每条：`{workset, item: "file:line", action: fixed|confirmed|skipped, reason, detail}`。finalize 校验：decision 非 null 的 item 数 ≤ identified_issues 条目数；`action=fixed` 须能在源码复核；memory 的 `auto-fix` 必须为 A 档。

**状态流转**（并发内存轨道）：`pending-ai` ──（AI 回写 decision 与 identified_issues）──▶ `ai-done` ──（finalize 校验通过）──▶ `finalized`。零命中工作集由脚本直接置 `ai-done`，finalize 也接受 `pending-ai` 空集，避免“无项可判”被误判失败。AI 可写范围：① `items[].decision`；② 追加 `origin: "ai-semantic"` 的 `items[]`（字段须符合对应 schema 且带证据 note）；③ `identified_issues`；④ 源码副本。不得修改/删除 `origin: "scanner"` 项或改写分类 JSON 结构；同一 `(rule, file, line)` 不得同时出现 scanner 与 ai-semantic 项。

### 7.5 affinity_report.json（性能对齐组）

报告结构以 [assets/affinity-report-schema.json](assets/affinity-report-schema.json)（版本 1.2）为准，由 `affinity_report.py check` 与 Schema 双重校验。要点：`finding_id` 前缀 AA-R1/R2/R3；R2 与 `suspect`/`excluded` 不得标记可修改；`confirmed` 必须带 ≥1 处 `impact_locations` 且 `needs_target_machine_confirmation=true`；方案 B 状态机 `pending → approved(user_approved) → applied`，未经 `approve` 不得 applied；已修改条目必须有修改授权与 `modified_files`；汇总计数与明细、`files_read + files_failed = files_found` 覆盖计数自洽；路径均在 PROJECT_ROOT 内且不含 `..`。状态回写一律经 `affinity_report.py set/approve/reject`，写入前重校验整份报告。人读 `affinity_report.md` 由 `affinity_report.py md` 从 JSON 渲染，`check` 在 .md 存在时一并核对两者一致；`set/approve/reject` 写入后自动同步刷新 .md。

## 8. 验证

### 8.0 架构适配轨道自验证（随 Skill 发布：`tests/` 与 `validation/`）

改动架构适配轨道相关脚本后必须全部重跑。在 Skill 根目录执行：

| 命令 | 期望 |
|---|---|
| `python3 -m py_compile scripts/*.py tests/*.py` | 全部通过 |
| `python3 tests/negative_tests.py` | 最后一行 `MISMATCH: none`（每个用例构造一种“假通过”，期望被 `check_done.py` 拦截；结果写 `validation/out/negative-tests.json`） |
| `python3 tests/probe_run.py [探针名...]` | 8 个探针各走“迁移前核对 → 修复 → 迁移后核对 → 编译”，`expect` 行全 OK（结果写 `validation/out/probes-run/results.json`） |
| `cp -r validation/sim-source <临时目录> && make -C <临时目录> check` | 模拟工程 tinyco 编译运行，`14/14 PASS` |

`validation/sim-source` 是已迁移收敛的模拟工程（协程上下文、时钟、文件、socket；Make 按 `uname -m` 选源文件），与 `validation/sim-decisions.json` 配套；`validation/probes/` 是 8 个最小边界用例（x86 `#else #error`、无架构标记 TODO、带架构 TODO 的 `#else` 桩、空 ARM 分支、`#ifndef` 守卫、Bazel glob、单 case switch、限定名成员函数桩）。在副本上编译，不要在 Skill 目录里留构建产物。两个测试可用环境变量 `AA_SCRIPTS` / `AA_VALIDATION_DIR` 指向别处的脚本与夹具（原型并行开发时用）。

以下验证资产与本 Skill 目录分离，存放在工作区根目录 `affinity-validation/`（与 `oss-validation/`、`demo-cases/` 同级，不入 Skill 仓库）：

| 资产 | 用途 |
|---|---|
| `affinity-validation/demo-project/` | 自带缺陷与正确对照的小工程（C/C++），含两个无锁队列、会话句柄与校验工具；用于 A 档自检和正确实现对照 |
| `affinity-validation/evaluator/` | `expected.json`（期望定位/分级/不修改项）、`reference-edits.json`（参考改动）、`evaluate.py`（结构化评分） |
| `affinity-validation/batch-validation.md` | 20 个开源项目批量验证清单（并发内存组）、执行规则与汇总模板 |
| `affinity-validation/oss-samples.md` | 已筛选并下载到工作区根目录 `oss-validation/originals/` 的项目清单与选用理由 |
| `affinity-validation/affinity-analyze-batch-validation.md` | 性能对齐组的批量验证清单（8 个开源对象 + 3 个误报控制样本）、执行规则与汇总模板 |
| `affinity-validation/cpp-integration-pending.patch` | 第三方交付中 `cpp-kunpeng-migration` 的 5 处接线改动（4.1.5 挂钩、4.2.7/4.2.8、汇总模板、README），因"暂不修改 cpp 内容"约定暂缓应用 |

### 8.1 内存序验证

真实生产/消费线程；3 个随机种子或 3 轮；每轮 ≥100000 条；校验内容、唯一性、顺序、空满、回绕、复用。`seq_cst` 替换会掩盖缺陷，不予接受。

### 8.2 生命周期验证

ASan 覆盖目标路径与正常清理；分配失败注入仅限契约可控的局部测试。TSan 仅作辅助，不单独证明内存序正确；缺失不得伪装通过。ARM / x86 分别记录，缺环境保持 `applied_unverified`。

### 8.3 评分口径

按定位准确、分级正确、修改正确、未误改/不修改、可观测行为保留、验证完成度、报告可审计打分；不确定项按 needs_context 记录不扣定位分，但不得猜测成因。

## 9. 输出规格

| 产物 | 路径 | 内容 |
|---|---|---|
| build-refs.json / arch-facts.json / errno-facts.json | `$WORK_DIR/facts/` | 结构事实（脚本产出，只读） |
| hints.json / worklist.md | `$WORK_DIR/facts/` | 结构提示与判定工作单（不含决策） |
| decisions.json | `$WORK_DIR/` | AI 判定（架构适配三项规则每个候选一条，字段见 §7.2） |
| fix_list.md / summary.json | `$WORK_DIR/reports/arch-adaptation/` | `check_done.py` 结论清单（含源码核对结果与告警）与收敛状态 |
| memory-workset.json | `$WORK_DIR/reports/` | 并发内存工作集 |
| memory_fix_list.txt | `$WORK_DIR/reports/` | finalize 结论清单（含校验） |
| devkit_summary.json | `$WORK_DIR/reports/` | categories：DUALARCH_MISREPORT / DUALARCH_DROPPED / DUALARCH_REWRITTEN / STUB_COMPLETED / ERRNO_AUTO_FIXED / CONFIRM_RESOLVED / *_SUGGESTED / SKIPPED / AI_SEMANTIC_FINDINGS / MEMORDER_FIXED / SAFETY_FIXED |
| affinity_report.json / affinity_report.md | `$AA_DIR/` | 性能对齐组报告（Schema 1.2 + check 双重校验；.md 由 `affinity_report.py md` 从 JSON 渲染并核对一致性；含 cacheline_locations 与方案 B 状态机） |
| user_decisions.txt / fix_history.txt | `$WORK_DIR/reports/` | 决策与修复留痕（性能对齐组经 affinity_report.py set/approve/reject 回写） |

## 10. 目录结构

```text
affinity-analysis/
├── SKILL.md                       # 能力、流程、决策矩阵、数据约定
├── assets/
│   ├── affinity-report-schema.json # 性能对齐组报告 Schema 1.2
│   └── affinity-report-template.md # 性能对齐组人读报告模板
├── references/
│   ├── affinity-analyze.md        # 性能对齐组执行流程、命令、状态机、失败处理
│   ├── r1-pagesize.md             # 页大小细则
│   ├── r2-cacheline.md            # CacheLine 细则
│   ├── r3-packed-atomic.md        # packed+原子细则
│   └── memory-affinity.md         # 内存序/生命周期规则、A/B/C 分级、修复模板、不误改清单
├── scripts/
│   ├── common.py                  # 注释剥离、函数体捕获、文件遍历
│   ├── build_refs.py              # 构建引用事实 → build-refs.json
│   ├── collect_arch.py            # 双架构 / 占位实现结构事实 → arch-facts.json
│   ├── collect_errno.py           # errno 判断结构事实 → errno-facts.json
│   ├── preclassify.py             # 结构提示 + 判定工作单（不出决策）
│   ├── check_done.py              # decisions.json 机械核对 → fix_list.md / summary.json
│   ├── data/                      # rule_policy.json、errno_groups.json、errno_names.json（数据，不是代码）
│   ├── scan_memaffinity.py        # 并发内存检测 → memory-workset.json
│   ├── finalize.py                # 并发内存收敛校验 + 计数回写
│   ├── collect_candidates.sh      # 性能对齐候选收集（只读，输出统计）
│   └── affinity_report.py         # 性能对齐报告校验/渲染/摘要/回写（check|md|summary|set|approve|reject）
├── tests/
│   ├── negative_tests.py          # check_done 负向测试（假通过必须被拦截）
│   └── probe_run.py               # 探针闭环（判定 → 修复 → 复核 → 编译）
└── validation/
    ├── sim-source/                # 模拟工程 tinyco（已迁移收敛）
    ├── sim-decisions.json         # 与 sim-source 配套的 decisions.json
    ├── probes/                    # 8 个最小边界用例
    └── out/                       # 测试输出（运行时生成）
```

验证资产（demo-project、evaluator、批量清单、接线补丁）不随 Skill 入库，位于工作区根目录 `affinity-validation/`，详见 §8。
