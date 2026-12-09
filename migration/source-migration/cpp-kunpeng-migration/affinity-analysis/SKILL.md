---
name: affinity-analysis
description: 面向 C/C++ 项目迁移到鲲鹏（aarch64）或实现 x86 与鲲鹏双架构兼容的亲和分析。通过脚本收集候选、由 AI 核对语义，处理 ARM 构建路径与 x86 分支误报、ARM 占位、errno/返回值、SPSC 队列内存序、指针生命周期、页大小、CacheLine 和 packed 原子访问问题。可独立执行，也可由 cpp-kunpeng-migration 主流程调用。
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
| 架构适配 | PORT-ERRNO-008 | errno/返回值单一假设兼容（E1/E2/E3 + 等价组） | §5.4、§6.3 |
| 并发内存 | PORT-MEMORDER-002 | 无锁队列发布/观察同步缺失 | §5.5、§6.4 |
| 并发内存 | SAFE-DOUBLEFREE-002 / SAFE-UAF-003 / SAFE-DANGLING-001 | 双重释放 / 释放后使用 / 持久句柄残留 | §5.6、§6.5 |
| 性能对齐 | PORT-PAGESIZE-001 | 页大小硬编码（4096/0x1000/4095 掩码用于 mmap 等） | [references/affinity-analyze.md](references/affinity-analyze.md)、[references/r1-pagesize.md](references/r1-pagesize.md) |
| 性能对齐 | PORT-CACHELINE-004 | CacheLine 大小硬编码（固定值用于 alignas、填充、步长；目标机任一级实测为 128B 且源码有固定 64B 命中时展示位置清单和提示） | [references/r2-cacheline.md](references/r2-cacheline.md) |
| 性能对齐 | PORT-PACKED-005 | packed 结构体与原子操作混用（方案 A 自动改 / 方案 B 待用户批准） | [references/r3-packed-atomic.md](references/r3-packed-atomic.md) |

性能对齐组的执行流程见 [对齐专项分析](references/affinity-analyze.md)，具体判据见上表，报告格式见 [Schema](assets/affinity-report-schema.json) 和 [模板](assets/affinity-report-template.md)。

- **职责边界**：ai-migration 命令行负责常规扫描（`porting src-mig`）与报告汇总；本 Skill 负责上述十条规则的语义判定、修复与验证，结论回写 `devkit_summary.json`（性能对齐组另写 `$AA_DIR/affinity_report.json`）。
- **触发方式**：
  - **独立触发**。用户给出代码库路径与工作目录，执行对应轨道的分析、改造和验证。
  - **主流程调用**。复用 `cpp-kunpeng-migration` 的源码副本和工作目录。4.1.6 在 DevKit 报告生成后只读复核 ARM 构建路径、x86 分支误报和数据对齐，4.2.8 在常规适配后处理占位、对齐、errno 和并发内存问题。阶段 5 验证并收敛，阶段 6 汇总。对齐专项文档所称的 4.1.5 对应主流程 4.1.6。专项失败时记录原因，跳过该项改动，其余步骤继续。
- **前置条件（硬性）**：PORT-STUB-006 必须在应用过 `src-mig` 常规适配 patch 之后排查。

## 2. 核心原则

- **脚本采集候选，AI 核对语义**。扫描器维护工作集并给出结构证据和初始建议。主 agent 核对实际构建、调用和业务契约后回写最终判定，再执行允许的改动。
- **AI 写入边界（DSL）**：AI 可回写 `items[].decision`，并在并发内存工作集写入 `items[].review`（见 §7.3）；可追加 `origin: "ai-semantic"` 的 `items[]`，用于脚本未覆盖但语义分析确认的问题（须含 rule/file/line/tier/decision/note，且不得与 scanner 项重复）；可写 `identified_issues`；可修改源码副本。其余 scanner 字段保留。上下文不足时只允许对已定位的上下文限行 `fallback_read`（±2 行），禁止整树扫描。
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
S1 环境准备：独立运行初始化 $WORK_DIR/{source,reports} 并拷贝源码副本
S2 构建路径识别（scan_dualarch.py 内完成）→ excluded_files.txt
S3 常规扫描与适配（前置）：ai-migration porting src-mig -r csv，Rule 项修复
S4 场景 A/B 检测：python3 scripts/scan_dualarch.py --project-root $PROJECT_ROOT --work-dir $WORK_DIR
S5 场景 A 改写：decision=rewrite 项生成 #if aarch64 对等实现
S6 场景 B 补齐：占位项按 §6.2 补齐（须在常规 patch 应用后）
S7 errno 处理：python3 scripts/scan_errno.py --project-root $PROJECT_ROOT --work-dir $WORK_DIR，按 §6.3 复核判断点和业务语义
S8 修改记录与验证：fix_history.txt + 编译 / 复扫
S9 finalize：python3 scripts/finalize.py --work-dir $WORK_DIR
```

### 3.2 并发内存轨道（M1~M6）

```text
M1 基线与范围：确定待分析文件、线程模型、构建方式；记录 ARM / x86 环境可用性
M2 候选检测：python3 scripts/scan_memaffinity.py --project-root $PROJECT_ROOT --work-dir $WORK_DIR
   → memory-workset.json（relaxed 索引位置、多释放路径、释放后使用、清理未置空）
M3 analyze：确认线程角色（生产者/消费者/单线程）、发布-观察关系、所有权链、别名
   → 在 review 记录语义分级和证据，保留原始 tier；C 档列出所需信息
M4 plan/fix：A 档在副本内修复；B 档只输出候选方案；C 档 needs_context；正确实现 no-change
M5 verify：内存序按 §8.1 真实并发校验；生命周期按 §8.2 ASan；每次应用后重跑受影响测试，
   出现回归回滚该修改并降级为候选
M6 记录与收敛：fix_history.txt + finalize.py 统一校验（auto-fix 仅限 A 档）
```

**用户确认环节**。独立运行时，需要用户确定改造方案或补充契约的条目，按 S5～S7、M3 或 R3 方案 B 逐项确认并记录到 `$WORK_DIR/reports/user_decisions.txt`。由主流程调用时，按 4.2.8 将候选和待确认项留给报告。R3 方案 B 以 `affinity_report.py approve/reject` 记录的决定为准，未批准时保留待确认。

### 3.3 性能对齐轨道（P1~P5）

性能对齐组的完整流程、判据与失败处理以 [references/affinity-analyze.md](references/affinity-analyze.md) 为准，此处仅列骨架：

```text
P1 前置：确定 PROJECT_ROOT / WORK_DIR（AA_DIR），$SKILL_DIR 即本 Skill 根目录（scripts/、assets/、references/ 与另两组共用同级）
P2 目标机缓存行与候选收集：
   在目标机执行 references/r2-cacheline.md 第 3 节的查询命令（读 L1/L2/L3 实测缓存行，
   读不到的层级保留为未知，按 affinity-analyze.md 3.0 填入报告 target_cache）
   bash $SKILL_DIR/scripts/collect_candidates.sh
   → 输出各专项的候选位置统计（R1/R2/R3），文件读取受限、只输出统计不产出文件
P3 逐专项判定：按 r1-pagesize / r2-cacheline / r3-packed-atomic 细则
   → R1 按情形表定 auto_modifiable；R2 只标 confirmed（必须带 cacheline_locations，逐条记录 assumed_size）；
     R3 判定方案 A（自动可改）/方案 B（需用户批准）
P4 生成报告：按 assets/affinity-report-schema.json（1.3）写 AA_DIR/affinity_report.json
   → python3 scripts/affinity_report.py check --no-md-check → md → md --check
     （先校验 JSON，再渲染 affinity_report.md，最后核对两份报告）
P5 摘要与回写：affinity_report.py summary 输出一行 JSON 摘要；
   修改动作（R1 与方案 A、已批准的方案 B）执行后用 affinity_report.py set 回写（同目录已有 Markdown 时自动刷新），
   方案 B 经 approve/reject 由用户表态
```

候选收集和判定阶段只读源码，获准的改造在源码副本上按 §6.6 执行。任一专项失败按入口文档 §5 记 `partial` 或 `failed`，其他轨道继续。

## 4. 命令行接口

| 脚本 | 命令 | 输出 | 退出码 |
|---|---|---|---|
| scan_dualarch.py | `python3 scripts/scan_dualarch.py --project-root <DIR> --work-dir <DIR> [--out <FILE>]` | `reports/dualarch-workset.json`、`reports/excluded_files.txt` | 0 成功；1 参数错误 |
| scan_errno.py | `python3 scripts/scan_errno.py --project-root <DIR> --work-dir <DIR> [--out <FILE>]` | `reports/errno-workset.json` | 0 成功；1 参数错误 |
| scan_memaffinity.py | `python3 scripts/scan_memaffinity.py --project-root <DIR> --work-dir <DIR> [--out <FILE>]` | `reports/memory-workset.json` | 0 成功；1 参数错误 |
| finalize.py | `python3 scripts/finalize.py --work-dir <DIR>` | `reports/{dualarch,errno,memory}_fix_list.txt`、更新 `devkit_summary.json` 与 status | 0 收敛通过；1 未判定或校验失败 |
| scripts/collect_candidates.sh | `bash scripts/collect_candidates.sh <PROJECT_ROOT> <workdir>` | stdout 一行 JSON 候选统计（不产出文件） | 0 成功；2 用法错误 |
| scripts/affinity_report.py | `python3 scripts/affinity_report.py check\|md\|summary\|set\|approve\|reject <report.json> [...]` | 报告校验、Markdown 渲染与核对、摘要、状态回写 | 0 正常；1 违规、不一致或拒绝；2 不可读；3 不存在 |

脚本均输出一行 JSON 摘要到 stdout；工作集默认落盘 `$WORK_DIR/reports/`（`--out` 可覆盖）。性能对齐组脚本的具体用法与约束见 [references/affinity-analyze.md](references/affinity-analyze.md)。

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
| 4 | 排除规则 | `.gitignore` / `.bazelignore` / 构建 `exclude` → not_in_arm（进 excluded_files.txt） |

显式排除/分支证据 > 构建引用 > 宏组合推断。解析为启发式，`build_evidence` 记录来源；AI 复核只允许限行 fallback_read。`drop`/`misreport` 必须有已解析证据链，否则回退 `confirm`。

`BUILD` 同时用于 Bazel 与 Blade：文件含 `if_else`/`env.get` 或祖先目录存在 `BLADE_ROOT` 时按 Blade 解析，否则按 Bazel 解析。Blade 分支证据记为 `blade:if_else@<BUILD>`，Bazel 记为 `bazel:select@<BUILD>`，不得把 Blade 工程误标为 Bazel。

已知边界：源码级判定以文件内预处理器架构宏为主，顶层 x86 intrinsics 头包含为兜底。若实现文件既不写架构宏、也不直接包含 x86 intrinsics 头（例如仅包含一个内部包装头，由该包装头间接引入），则不会被单独命中；vendored 第三方、测试/基准/示例代码按既有规则降级为 skip/跳过，不计入迁移阻塞。遇到 0 命中的 x86 专用工程应结合构建错误与 `excluded_files.txt` 复核，不能仅凭 0 命中判定无需迁移。

### 5.3 场景 B 不可用代码形态（PORT-STUB-006）

函数体捕获用括号深度计数（跳过 `#` 指令行），不用嵌套正则。满足任一形态 + 任一触发标记（邻近 400 字符内：`aarch64`/`arm64`/`__aarch64__`/`__arm__`/`ARM`）：

| # | 形态 | 判定 |
|---|---|---|
| B1 | 常量返回 | 函数体全部语句为 `return (0\|0L\|0LL\|-1\|-1L\|-1LL\|NULL\|nullptr\|false\|true);` |
| B2 | 空实现 | 函数体为空 |
| B3 | 注释占位 | 邻近 400 字符含 `TODO/FIXME/XXX/not implemented/N/A/stub`，且函数体为 B1/B2 平凡体 |
| B4 | 空 ARM 分支 | `#if/#elif __aarch64__` 分支体内无任何非预处理语句（仅空行或 `#include/#define` 视为非空）；带 `TODO/FIXME/...` 占位注释记 `placeholder`，带其他说明性注释视为有意空分支不上报 |

B4 是分支级判定（`func: null`、`line` 为 `#elif` 行号），与函数级 B1–B3 独立。同文件已有可执行 stub 项时，文件级 `misreport` 项自动去重，避免同文件双报。

判定收紧：`not_in_arm_build` → `severity: info`、`decision: skip`；`unknown` → `confirm`。

### 5.4 errno 候选点与等价组（PORT-ERRNO-008）

统计前剥离注释与字符串。E1 为单 errno 的 if 判断，E2 为 switch 单 case，E3 为返回值与 errno 联合判断。`single-errno` 和 `multi-errno` 只记录函数内出现的错误码数量。每个候选判断点都需单独核对分支语义。

| 组名 | 错误码 | 典型系统调用 |
|---|---|---|
| perm | `EACCES` ↔ `EPERM` | `open`, `access`, `chmod`, `bind`, `ioctl` |
| again | `EAGAIN` ↔ `EWOULDBLOCK` | `read`, `write`, `accept`, `recv`, `send` |
| path | `ENOENT` ↔ `ENOTDIR` | `open`, `stat`, `access` |
| space | `ENOSPC` ↔ `EDQUOT` | `write`, `mkdir`, `ftruncate` |

与 `scan_errno.py` 的 `ERRNO_EQUIV_GROUPS` 同步维护。`finalize.py` 的覆盖校验以**候选所在函数体**为范围（括号深度定位，容纳 `#if/#endif` 与多行 `switch/default`；无函数包裹时退回 ±5 行窗口），只在剥离注释/字符串后的代码区按词边界匹配 errno；E2 自动修复还要求出现 `default` 兜底。注释里提到等价 errno 不能作为“已修复”证据（`//` 与 `/* */` 均剥离）。

### 5.5 内存序（PORT-MEMORDER-002）

识别"索引对 + 槽位数组"形状的队列：发布方写槽位后 store 索引，观察方 load 对端索引后读槽位。正确关系：发布 store `release`、观察 load `acquire`、本线程自身索引 `relaxed`、纯统计 relaxed。

判定缺陷需同时满足：SPSC 双线程角色明确；两条同步链至少一条缺 release/acquire；缺失位置直接承担 payload 发布或对端观察。跨文件封装按 [内存序判据](references/memory-affinity.md) §2.2 追踪调用链，以 `review` 记录结论和证据。

`volatile` 索引结合槽位数组和 `__sync_*`、`__atomic_*` 或 CAS 时，扫描器给 C 档候选。索引可在同一声明中，也可相邻声明一对前后缀一致的 `head/tail`，如 `m_head`、`m_tail`。线程角色不清楚时记录所需证据。完整判据见 [references/memory-affinity.md](references/memory-affinity.md) §2。

### 5.6 指针生命周期（SAFE-*）

| 规则 | 判据 |
|---|---|
| SAFE-DOUBLEFREE-002 | 同一函数内，同一执行路径多次释放同一指针，如提前释放后经 goto 进入公共 cleanup |
| SAFE-UAF-003 | 释放后同一指针或别名仍被读取/解引用/传递 |
| SAFE-DANGLING-001 | `close/destroy/drop` 释放成员后未置空，调用方仍以非空判断再次清理 |

释放点含 `free`、`delete` 和 `delete[]`。封装名称仅用来定位候选，自动修复需核对指针类型、释放契约及所有权。复核时区分提前返回、重新分配后使用新对象、别名继续使用旧对象。判据和对照见 [references/memory-affinity.md](references/memory-affinity.md) §3。

## 6. 决策与修复策略

### 6.1 场景 A 决策矩阵

| 情形 | 构建配置 | decision | 输出 |
|---|---|---|---|
| 未纳入 ARM 构建 | 已解析 | `drop` | 整条不报，进 excluded_files.txt |
| 纳入 ARM 构建，且有证据表明命中的 x86 分支未编入，ARM 分支已有有效实现 | 已解析 | `misreport` | 将对应 x86 分支标为 `info` |
| 纯 x86-only 且参与 ARM 构建，可确认对等实现 | 已解析 | `rewrite` | 为 ARM 新增对等实现，保留原 x86 实现 |
| 参与 ARM 构建但缺少对等实现或调用契约 | 已解析 | `confirm` | 记录建议及缺失证据 |
| 无法解析构建配置 | 未解析 | `confirm` | 保守，不主动改写 x86 分支 |

### 6.2 场景 B 补齐流程

1. 提取调用方契约（返回语义、错误语义、应有功能）；
2. 找参考实现：同文件 `#else`/`#elif __x86_64__` > 同模块同名符号 / 同 API 族；
3. 生成 ARM64 对等实现并保留契约；无参考则给方案标 `high` 交用户；
4. 纯编译开关/空操作桩保留占位降 `info`（`skip`）。

### 6.3 errno 修复策略

| 情形 | 处理 |
|---|---|
| 同一判断点、同一等价组，且接口和调用方证据支持同一种业务处理 | `auto-fix`，只在该判断点合并适用错误码 |
| 单一 errno switch（E2） | 确认处理语义一致后合并 case，并核对 `default` 兜底 |
| 返回值与 errno 联合判断（E3） | 保留原失败条件和返回值语义，仅修改适用的 errno 判断 |
| 多判断点或多 errno（multi-errno） | 逐个核对受影响判断点。已有区别处理的保留原分支 |
| 语义不明、超出等价组或会改变行为 | `confirm`，记录建议和待确认项 |
| 仅检查通用失败返回值、与单一 errno 假设无关 | `skip`，写明依据 |

### 6.4 内存序修复策略

| 档 | 处理 |
|---|---|
| A | SPSC 角色明确：发布 store 改 `release`，观察 load 改 `acquire`，本线程索引保持 `relaxed`；C11 保持 `atomic_*_explicit` 语法 |
| B | 发布关系未闭合的封装或多生产者协议：给出关系、建议改点、假设及并发验证计划 |
| C | 线程角色未知：`needs-context`，列出需补充的契约信息 |
| no-change | 已正确同步/纯统计/锁内使用/单线程 |

### 6.5 生命周期修复策略

| 场景 | 修复 |
|---|---|
| goto cleanup 重复释放 | 提前释放后置空。公共 cleanup 按释放契约判空 |
| 别名 UAF | B 档候选。评估是否能先取值再释放，保留原有结果 |
| 持久句柄 | `free(s->buffer); s->buffer = NULL;` |
| new[]/delete[] | `delete[] data; data = nullptr; result = 5;` |

修复必须保留返回值、payload 校验、正常/提前退出路径与可观测行为；B 档不改代码，只出方案。

### 6.6 性能对齐组判定与修复边界

| 专项 | 判定 | 修改边界 |
|---|---|---|
| R1 页大小 | 按用途逐条判 confirmed/suspect/excluded；按 r1 细则情形表定 `auto_modifiable` | 替换为 `sysconf(_SC_PAGESIZE)`/`getpagesize()`；掩码/对齐运算改用 `(v + mask) & ~mask` 通用式；含义非页大小时 excluded |
| R2 CacheLine | 只标 confirmed（必须带 ≥1 处 `cacheline_locations`），**不得标记可修改** | 不出补丁、不给 64→128 的建议、不逐项生成调优评估；目标机任一级实测为 128B 且源码有固定 64B 命中时展示位置清单和一句提示，是否调整由用户结合实际负载处理 |
| R3 packed+原子 | 方案 A（去 packed 恢复自然对齐）或方案 B（分离 packed 线格式和对齐的运行时结构） | 方案 A 满足准入后可修改并编译复扫。方案 B 经 `approve` 后才能修改并标记 applied |

完整情形表、禁止替代方案（不得用 memcpy/普通赋值替代原子操作）与失败处理见 [references/affinity-analyze.md](references/affinity-analyze.md) 与 [references/](references/affinity-analyze.md) 下 r1~r3 细则。本组修改留痕走 `affinity_report.py set` 回写报告，不写 fix_history.txt。

## 7. 工作集 Schema 与 DSL 约定

**状态流转**：`pending-ai` ──（AI 回写 decision 与 identified_issues）──▶ `ai-done` ──（finalize 校验通过）──▶ `finalized`。零命中工作集由脚本直接置 `ai-done`，finalize 也接受 `pending-ai` 空集，避免“无项可判”被误判失败。

**AI 可写范围**按 §2 执行，`review` 仅用于并发内存工作集。同一 `(rule, file, line)` 不得同时出现 scanner 与 ai-semantic 项。

### 7.1 dualarch-workset.json

顶层：`workset` / `rule_ids` / `source_root` / `generated_by` / `build_evidence[{source, decided}]` / `items[]` / `identified_issues[]` / `status`。

| items[] 字段 | 说明 |
|---|---|
| `kind` | `dualarch` / `stub` |
| `file` / `func` / `line` | 位置 |
| `hits[]` | `{line, code, arch}` 行级 x86 命中（dualarch） |
| `forms` / `trigger` | B 形态 / 触发标记（stub） |
| `category` / `build_path` | 分类 / in_arm_build、not_in_arm_build、unknown |
| `evidence` / `reference` | 证据来源 / 参考实现候选 |
| `suggested_decision` / `decision` / `severity` / `note` | 脚本建议 / AI 结论 / 级别 / 依据 |

decision 枚举：`drop` / `misreport` / `rewrite` / `confirm` / `skip`。

### 7.2 errno-workset.json

| 字段 | 说明 |
|---|---|
| `path` / `source_fragment` / `context_before` / `context_after` | 位置与 ±2 行上下文 |
| `candidate_sites[]` | `{line, kind: E1/E2/E3, errno, func_errnos[], context, group, has_default}` |
| `suggested_decision` / `decision` | `auto-fix` / `confirm` / `skip` |
| `patch_tpl` / `severity` / `notes[]` | 修复模板 / 级别 / 提示 |

### 7.3 memory-workset.json

| 字段 | 说明 |
|---|---|
| `kind` | `memorder` / `safety` |
| `rule` | PORT-MEMORDER-002 / SAFE-DOUBLEFREE-002 / SAFE-UAF-003 / SAFE-DANGLING-001 |
| `file` / `line` / `func` / `code` | 位置、函数与命中代码 |
| `symbol` / `op` / `lang` / `spsc_shaped` / `file_has_release_acquire` | 内存序：原子量、操作、C/C++、是否队列形状、文件是否已有同步 |
| `var` / `aliases` / `alias_only` / `release_paths` / `goto_cleanup` | 生命周期：指针、别名、是否仅别名仍被使用、释放路径数、是否有 goto cleanup |
| `tier` | 脚本初始分级，或 AI 补充项的初始分级 |
| `review` | 可选，`{tier: "A" / "B" / "C", evidence: "文件:行及判定依据"}`。finalize 优先用它校验并汇总；缺省时使用原 `tier` |
| `suggested_decision` / `decision` / `severity` / `note` | 建议 / AI 结论 / 级别 / 依据 |

decision 枚举：`auto-fix`（仅 A 档）/ `candidate`（B 档）/ `needs-context`（C 档）/ `no-change`（正确实现）。

### 7.4 identified_issues 记录格式

每条记录字段为 `workset`、`item`（`file:line`）、`action`（`fixed`、`confirmed` 或 `skipped`）、`reason` 和 `detail`。执行者对照补丁和测试复核 `fixed`。finalize 校验工作集和留痕数量，memory 的 `auto-fix` 必须为 A 档。

### 7.5 affinity_report.json（性能对齐组）

报告结构以 [assets/affinity-report-schema.json](assets/affinity-report-schema.json)（当前版本 1.3；1.2 为历史报告，继续可读、可校验）为准，由 `affinity_report.py check` 与 Schema 双重校验。要点：`finding_id` 前缀 AA-R1/R2/R3；R2 与 `suspect`/`excluded` 不得标记可修改；`confirmed` 必须带 ≥1 处 `impact_locations` 且 `needs_target_machine_confirmation=true`；方案 B 状态机 `pending → approved(user_approved) → applied`，未经 `approve` 不得 applied；已修改条目必须有修改授权与 `modified_files`；汇总计数与明细、`files_read + files_failed = files_found` 覆盖计数自洽；路径均在 PROJECT_ROOT 内且不含 `..`。状态回写一律经 `affinity_report.py set/approve/reject`，写入前重校验整份报告。

## 8. 验证（工作区 affinity-validation/，不在本 Skill 目录内）

验证资产与本 Skill 目录分离，独立存放在工作区根目录 `affinity-validation/`（与 `oss-validation/`、`demo-cases/` 同级，不入 Skill 仓库）：

| 资产 | 用途 |
|---|---|
| `affinity-validation/demo-project/` | 自带缺陷与正确对照的小工程（C/C++），含两个无锁队列、会话句柄与校验工具；用于 A 档自检和正确实现对照 |
| `affinity-validation/evaluator/` | `expected.json`（期望定位/分级/不修改项）、`reference-edits.json`（参考改动）、`evaluate.py`（结构化评分） |
| `affinity-validation/batch-validation.md` | 20 个开源项目批量验证清单（并发内存组）、执行规则与汇总模板 |
| `affinity-validation/oss-samples.md` | 已筛选并下载到工作区根目录 `oss-validation/originals/` 的项目清单与选用理由 |
| `affinity-validation/affinity-analyze-batch-validation.md` | 性能对齐组的批量验证清单（8 个开源对象 + 3 个误报控制样本）、执行规则与汇总模板 |

### 8.1 内存序验证

真实生产/消费线程；3 个随机种子或 3 轮；每轮 ≥100000 条；校验内容、唯一性、顺序、空满、回绕、复用。`seq_cst` 替换会掩盖缺陷，不予接受。

### 8.2 生命周期验证

ASan 覆盖目标路径与正常清理；分配失败注入仅限契约可控的局部测试。TSan 仅作辅助，不单独证明内存序正确；缺失不得伪装通过。ARM / x86 分别记录，缺环境保持 `applied_unverified`。

### 8.3 评分口径

按定位准确、分级正确、修改正确、未误改/不修改、可观测行为保留、验证完成度、报告可审计打分；不确定项按 needs_context 记录不扣定位分，但不得猜测成因。

## 9. 输出规格

| 产物 | 路径 | 内容 |
|---|---|---|
| dualarch-workset.json / errno-workset.json / memory-workset.json | `$WORK_DIR/reports/` | 三类工作集 |
| excluded_files.txt | `$WORK_DIR/reports/` | 排除对象清单（含证据） |
| dualarch_fix_list.txt / errno_fix_list.txt / memory_fix_list.txt | `$WORK_DIR/reports/` | finalize 结论清单（含校验） |
| devkit_summary.json | `$WORK_DIR/reports/` | categories：DUALARCH_MISREPORT / STUB_COMPLETED / ERRNO_AUTO_FIXED / MEMORDER_FIXED / SAFETY_FIXED |
| affinity_report.json / affinity_report.md | `$AA_DIR/` | 性能对齐组报告（Schema 1.3 + check 双重校验；含目标机缓存行实测 target_cache、cacheline_locations 与方案 B 状态机；Markdown 由 `md` 从 JSON 渲染） |
| user_decisions.txt / fix_history.txt | `$WORK_DIR/reports/` | 决策与修复留痕（性能对齐组经 affinity_report.py set/approve/reject 回写） |

## 10. 目录结构

```text
affinity-analysis/
├── SKILL.md                       # 能力、流程、决策矩阵、schema
├── assets/
│   ├── affinity-report-schema.json # 性能对齐组报告 Schema 1.3（兼容历史 1.2）
│   └── affinity-report-template.md # 性能对齐组人读报告模板
├── references/
│   ├── affinity-analyze.md        # 性能对齐组执行流程、命令、状态机、失败处理
│   ├── r1-pagesize.md             # 页大小细则
│   ├── r2-cacheline.md            # CacheLine 细则
│   ├── r3-packed-atomic.md        # packed+原子细则
│   └── memory-affinity.md         # 内存序/生命周期规则、A/B/C 分级、修复模板、不误改清单
├── scripts/
│   ├── common.py                  # 注释剥离、函数体捕获、文件遍历
│   ├── scan_dualarch.py           # 架构适配检测 → dualarch-workset.json
│   ├── scan_errno.py              # errno 检测 → errno-workset.json
│   ├── scan_memaffinity.py        # 并发内存检测 → memory-workset.json
│   ├── finalize.py                # 收敛校验 + 计数回写
│   ├── collect_candidates.sh      # 性能对齐候选收集（只读，输出统计）
│   └── affinity_report.py         # 性能对齐报告校验/Markdown 渲染/摘要/回写（check|md|summary|set|approve|reject）
```

外部验证资产（demo-project、evaluator、批量清单）位于工作区根目录 `affinity-validation/`，详见 §8。
