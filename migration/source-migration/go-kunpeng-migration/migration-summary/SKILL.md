---
name: migration-summary
description: Go 鲲鹏迁移的迁移总结报告生成子 Skill。作为 go-kunpeng-migration 阶段 6 被调用，或用户需要生成 Go 鲲鹏迁移总结报告、统计阶段耗时、梳理修改清单或归档迁移成果时使用。负责汇总各阶段执行结果、耗时、修改文件及修改内容，并输出风险、遗留问题和后续建议。不负责环境检测、源码适配和编译修复。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# 迁移报告总结功能描述

本阶段在编译验证成功后汇总整个迁移过程的关键信息，生成结构化总结报告。

**执行方式**：作为 go-kunpeng-migration 主 Skill 的阶段6 子 Skill 调用。

**前置条件**：阶段 5 双架构构建与适用专项验证完成。构建成功但目标机验证未执行时，可按主流程生成明确“待验证”的报告；专项测试失败未解决时不按正常完成流转。报告状态取实际记录，不用“编译成功”替代运行、语义或性能结论。

**输入参数**：

本子 Skill 接收以下三个路径变量作为输入：

- `<项目绝对路径>` -> `PROJECT_ROOT`
- `<工作目录绝对路径>` -> `WORK_DIR`
- `<skill目录绝对路径>` -> `SKILL_DIR`（go-kunpeng-migration skill 目录）

- `SKILL_DIR`：本 skill 自知（go-kunpeng-migration 目录 = 本子 skill 目录的上一层）。
- `PROJECT_ROOT`、`WORK_DIR`：主编排调用时由主编排传入；独立调用时优先从用户提示词取，未提供则向用户提问获取。

---

# 使用流程

## 1. 收集各阶段执行时长

读取 `$WORK_DIR/reports/timeline.log`（由主编排在各阶段边界记录），计算各阶段时长。

timeline.log 格式（每行一条）：
```
PHASE_1_START|2024-01-01 10:00:00
PHASE_1_END|2024-01-01 10:15:30
PHASE_2_START|2024-01-01 10:16:00
...
```

**时长计算**：对每个阶段，END 时间戳 - START 时间戳。若某阶段因人工介入未正常结束（记录了 `PHASE_X_ABORT`），标注"未完成"。

输出到报告的"各阶段执行时长"表格：

| 阶段 | 描述 | 开始时间 | 结束时间 | 时长 |
|------|------|---------|---------|------|
| 1 | 环境检测与准备 | <时间> | <时间> | <XX分XX秒> |
| 2 | 依赖分析与静态兼容性评估 | <时间> | <时间> | <XX分XX秒> |
| 3 | 用户确认与切换 | <时间> | <时间> | <XX分XX秒> |
| 4 | 源码迁移扫描与适配 | <时间> | <时间> | <XX分XX秒> |
| 5 | 编译验证循环 | <时间> | <时间> | <XX分XX秒> |
| **合计** | | | | <总时长> |

---

## 2. 收集所有修改文件及修改点描述

从以下来源汇总修改信息：

1. **git diff 与新增文件**：执行 `git -C $PROJECT_ROOT diff --stat`、`git -C $PROJECT_ROOT diff --name-only`，再用 `git -C $PROJECT_ROOT ls-files --others --exclude-standard` 枚举未跟踪路径；与本次 `source_changes.txt` / `fix_history.txt` 的实际改造清单核对后，仅纳入本次迁移文件，不能把其他未跟踪文件一并交付
2. **fix_history.txt**：读取阶段 4/5 的文件路径、修改范围、根因描述，以及实际执行的 Native 源码改造、重生成或集成记录
3. **DevKit 扫描报告**：读取 `$WORK_DIR/reports/devkit-*/` 中的扫描结果，获取阶段 4 源码修改记录
4. **dependency-analysis 报告**：读取阶段 2 报告中的依赖切换记录（go.mod、BUILD 等构建配置文件修改）

输出到报告的"修改文件清单"表格：

| 序号 | 文件路径 | 修改点描述（怎么改的） | 修改原因（x86->arm 为何要改） |
|------|---------|------|------|
| 1 | src/simd_amd64.s | 新增 src/simd_arm64.s 文件，提供 arm64 等价汇编实现 | Go 汇编文件仅有 amd64 实现，缺少 arm64 版本 |
| 2 | cgo_src.go | 用 //go:build amd64 和 //go:build arm64 隔离 CGO 中的 x86 intrinsics | CGO 代码中使用 x86 AVX intrinsics，鲲鹏不支持 |
| 3 | go.mod | 新增 arm64 依赖或版本约束 | 需为 arm64 单独配置依赖版本 |
| ... | | | |

**合并去重**：修改文件清单需合并阶段 2（依赖切换）、阶段 4（DevKit 源码适配）、阶段 5（fix_history 修复）三个来源，按文件路径去重--同一文件在多阶段改动合并为一行。各列填充：
- `修改点描述`（怎么改的）：取自来源的修复操作
- `修改原因`（x86->arm 为何要改）：取自来源的根因/问题描述

---

## 3. 生成 patch 文件

将源码与构建配置的改动导出为 patch 文件，供归档与跨环境应用。二进制文件（如 `.so`/`.a`/`.o`/`.dll`/`.dylib`/`.exe`/`.bin` 及图片/压缩包等）不纳入 patch，改为在报告中说明。

### 3.1. 确定本次迁移文件范围

依据第 2 节的实际改造记录，生成 `$WORK_DIR/reports/migration_files.txt`：每行一个相对 `PROJECT_ROOT` 的文件路径，含本次修改、删除和新增未跟踪的源码/构建文件（如 `_arm64.s`、`_arm64.go`）。逐项核对清单，不将无关未跟踪文件或既有用户改动计入本次成果；同文件混有其他改动时须先复核将要交付的差异。路径应为仓库内的具体文件，不使用目录、通配符或带换行的文件名。

### 3.2. 通过临时索引生成 patch

普通 `git diff HEAD` 不包含未跟踪的新文件。下例在工作目录建立独立临时索引，仅暂存清单内路径以导出差异，**不修改真实 Git 索引、工作树或 HEAD**；临时目录结束后删除。二进制内容与下列二进制扩展名一并排除，新增文件也纳入检测。

```bash
python3 - "$PROJECT_ROOT" "$WORK_DIR" <<'PY_PATCH'
import os
from pathlib import Path
import subprocess
import sys
import tempfile

project = Path(sys.argv[1]).resolve()
reports = Path(sys.argv[2]).resolve() / "reports"
paths = [line for line in (reports / "migration_files.txt").read_text(encoding="utf-8").splitlines() if line]
if not paths:
    raise SystemExit("迁移文件清单为空；先核对实际改造记录")
for name in paths:
    path = Path(name)
    if path.is_absolute() or ".." in path.parts or path == Path(".") or (project / path).is_dir():
        raise SystemExit(f"仅接受仓库内具体文件的相对路径：{name}")

with tempfile.TemporaryDirectory(prefix="migration-patch-", dir=reports) as temp_dir:
    env = dict(os.environ, GIT_INDEX_FILE=str(Path(temp_dir) / "index"))
    def git(*args):
        return subprocess.run(["git", "-C", str(project), *args], env=env,
                              check=True, stdout=subprocess.PIPE).stdout
    git("read-tree", "HEAD")
    for name in paths:
        git("--literal-pathspecs", "add", "-A", "--", name)
    numstat = git("diff", "--cached", "HEAD", "--numstat", "--no-renames", "-z")
    binary_suffixes = {".so", ".a", ".o", ".dll", ".dylib", ".exe", ".bin",
                       ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".zip", ".tar", ".gz", ".tgz"}
    binary_paths = []
    for record in numstat.split(b"\0"):
        if not record:
            continue
        added, removed, raw_name = record.split(b"\t", 2)
        name = os.fsdecode(raw_name)
        if added == b"-" or removed == b"-" or Path(name).suffix.lower() in binary_suffixes:
            binary_paths.append(name)
    (reports / "binary_changes.txt").write_bytes(git("diff", "--cached", "HEAD", "--numstat", "--no-renames"))
    (reports / "binary_files.txt").write_text("".join(name + "\n" for name in binary_paths), encoding="utf-8")
    exclusions = [":(top,literal,exclude)" + name for name in binary_paths]
    patch = git("diff", "--cached", "HEAD", "--no-renames", "--", ".", *exclusions)
    (reports / "migration.patch").write_bytes(patch)
PY_PATCH
```

输出后核对 patch 中确有清单里的新增 arm64 实现、声明与构建约束，且无无关路径；通过真实索引状态前后比对确认原暂存内容未变化。没有改动的清单路径不产生差异。二进制文件在报告中单独说明。patch 保存到 `$WORK_DIR/reports/migration.patch`。

---

## 4. 收集重要提示与建议

### 提示来源

| 来源 | 提取内容 |
|------|---------|
| 阶段 1 环境报告 | Go 版本、CGO 编译器、安装/升级的工具及版本 |
| 阶段 2 依赖报告 | 需用户决策的依赖、静态证据不足或仍待编译/运行验证的私有库/CGO 依赖；阶段 2 结论不作为验证通过的证据 |
| 阶段 3 用户决策 | 用户选择"跳过"的依赖及降级方案、用户确认切换的分支/版本 |
| 阶段 4 DevKit 报告 | 仍有潜在风险但未修改的扫描项、需人工验证的适配点 |
| 阶段 4/5 `fix_history.txt`、`source_changes.txt` | 本次实际执行的 Native 源码改造、重生成或集成及其结果，用于判断是否输出 Native 平台提醒；使用 Plan9 语料时另提取规则/父项、KR、成立条件、选定路线、工具链/CPU/VL及验证与性能结果 |
| 阶段 5 编译日志 | x86 双架构兼容性验证提示、编译尝试次数、交叉编译 vs 原生编译 |
| `$WORK_DIR/kunpeng_confirmed.md` | 本次迁移新增登记的 ARM 适配依赖（供后续项目复用） |

**Native 平台提醒（条件输出）**：根据本次阶段 4/5 记录中的具体 Native 文件/函数、实际操作及结果，确认执行了 Native 生成链的源码改造、重生成或集成时，在报告和最终回复的“建议关注”中加入以下固定提醒：“Native迁移优化仅支持鲲鹏平台运行。此说明仅针对本次新增或更新的 arm64 Native 优化路径，原有 x86 分支保持原来的运行支持范围。”仅识别依赖、读取文档或准备工具不触发；不得仅因出现 Native 关键词或存在历史任务记录而输出。未执行时省略整条提醒。

**Plan9 语料应用汇总（条件输出）**：本次实际使用映射语料指导适配时，按[语料接入说明](../source-migration-scan/references/plan9-corpus-integration.md)从阶段 4/5 记录汇总文件/函数、规则ID及父项、KR、原分类、采用路线与路线分类、条件核查、实际工具链/CPU能力/VL、构建/语义/性能状态和日志依据。复用报告模板中的条件小节；只读取过语料而未采用时，不伪造改造结果。D/E/U、语料条目数或路线数均不是已实现覆盖率；缺目标机或缺实测时明确“待验证”，不宣称获得优化收益。

### 报告中的提示格式

```
## 重要提示与建议

### 必须执行
- [ ] x86 双架构兼容性验证：在 x86 环境执行编译，确认迁移修改未破坏原有 x86 编译
- [ ] <其他必须用户手动执行的步骤>

### 建议关注
- <满足上述 Native 条件时填入固定平台提醒；未执行则省略>
- <依赖名> 的 ARM 兼容性未完全验证，建议在生产环境部署前进行完整功能测试
- <文件名> 中的 <函数名> 使用纯 Go 替代汇编实现，性能可能下降，建议后续优化为 arm64 汇编
- CGO 依赖 <库名> 的 arm64 版本为源码编译，建议后续推动上游提供官方 arm64 预编译包

### 本次迁移产出
- `$WORK_DIR/kunpeng_confirmed.md` 新增登记： <依赖名1>、<依赖名2>
- 编译尝试次数：<N> 次
- 最终编译状态：成功
- 编译方式：<交叉编译 / ARM 原生编译>
```

---

## 5. 收集迁移过程摘要指标

供报告「四、迁移过程摘要」表填充。逐阶段从对应报告抽取关键结果，**无需重新执行检测**：

| 阶段 | 关键结果 | 数据来源 |
|------|---------|---------|
| 1 环境检测 | 识别的构建系统、Go 版本、CGO 状态、安装/升级的工具及版本 | `$WORK_DIR/reports/environment_check_report.md` |
| 2 依赖分析 | Go 模块依赖总数、CGO 依赖数、Go 汇编文件数、命中免检清单数、待确认数 | `$WORK_DIR/reports/dependency_analysis_<项目名>.md` + `stage_2_pending_items.md` + `stage_2_switch_list.md` |
| 3 用户确认 | 确认项数、切换依赖数 | `$WORK_DIR/reports/user_decisions.txt` + `stage_2_switch_list.md` |
| 4 源码迁移扫描 | 扫描问题数、已修复数、按类型分布 | `$WORK_DIR/reports/devkit_summary.json`（`categories` 字段）+ `source_changes.txt` |
| 5 编译验证 | 编译尝试次数、修复错误数、最终结果（成功）、编译方式 | `$WORK_DIR/reports/fix_history.txt` 中本次阶段 5 的实际编译尝试记录，并与对应 `logs/build_<N>.log` 核对；Native 改造、生成、集成及说明条目不计入编译次数；最终结果=成功（阶段6前置条件已保证） |

### 5.1 编译命令与编译产物路径（直接获取）

报告「六、编译产物与编译命令」需填入本次 ARM 编译**实际使用**的编译命令与**实际产物**路径。这两项不依赖阶段 5 额外登记，生成报告时直接获取。

获取来源（优先用上下文，上下文不可得时退回最后一次编译日志）：

- **编译命令**：优先从本次迁移上下文取；上下文不可得时，读最后一次编译日志（`$WORK_DIR/logs/build_*.log` 中编号最大的那个，即最终成功的那次尝试），从中确认实际执行的命令。
- **编译产物路径**：优先从上下文取阶段 5 实际产出的目录/二进制路径；上下文不可得时，从最后一次编译日志提取产物输出路径，必要时 `find` 确认实际位置。

> 两项都取「实际值」而非「模板还原值」；上下文与日志都无法确认时，在报告中标注「未记录」并说明，不得用拼装命令冒充实际命令。

---

## 6. 生成总结报告

将 1 ~ 5 的内容整合为一份完整的 Markdown 报告，保存到：

```
$WORK_DIR/reports/migration_summary_report.md
```

**报告完整结构模板**见 [assets/migration_summary_report_template.md](assets/migration_summary_report_template.md)。生成报告时按该模板填充 1 ~ 5 的内容；模板「六、编译产物与编译命令」中的编译命令与编译产物路径按第 5.1 节直接获取。

---

## 7. 输出要求（硬性约束）

报告生成后，必须按以下结构向用户输出最终回复。这是用户看到的迁移收尾信息，**不得省略关键段、不得自由发挥**；完整明细落报告文件，终端只给摘要 + 可执行要点 + 路径。

```
================ 鲲鹏迁移结果 ================
状态：<适用验证通过 / 编译成功，目标验证待完成>   总耗时：<XX分XX秒>（6 个阶段）

【各阶段时长】
- 1 环境检测与准备：<XX分XX秒>
- 2 依赖分析与静态兼容性评估：<XX分XX秒>
- 3 用户确认与切换：<XX分XX秒>
- 4 源码迁移扫描与适配：<XX分XX秒>
- 5 编译验证循环：<XX分XX秒>

【产物】
- 总结报告：$WORK_DIR/reports/migration_summary_report.md
- 迁移 patch：$WORK_DIR/reports/migration.patch（源码+构建配置，排除二进制）
- 编译命令：<实际执行的编译命令>
- 编译产物路径：<实际产物路径>

【修改统计】
- 修改文件 <N> 个：源码文件 <N> / 构建配置文件 <N> / Go 汇编文件 <N> / 其他 <N>
- 编译尝试 <N> 次，修复错误 <N> 处

【必须执行】
- [ ] x86 双架构兼容性验证：在 x86 环境编译，确认迁移未破坏原有 x86 构建
- [ ] <其他必须用户手动执行的步骤，无则省略>

【建议关注】
- <按第 4 节条件填入 Native 固定平台提醒；未执行则省略>
- <依赖名> ARM 兼容性未完全验证，部署前建议完整功能测试
- <文件:函数> 纯 Go 替代汇编，性能可能下降，建议后续 arm64 汇编优化
- 无则省略本段

【本次迁移产出】
- kunpeng_confirmed.md 新增登记：<依赖1>、<依赖2>（供后续项目复用，无则省略）
================================================
```

---

## 8. 快速检查清单

阶段 6 完成后，确认以下所有项均已完成：

- [ ] timeline.log 已读取，各阶段时长已计算
- [ ] git diff 已执行，修改文件完整列表已获取
- [ ] fix_history.txt 已读取，修改点描述已汇总
- [ ] 重要提示与建议已从各阶段报告中提取
- [ ] 迁移过程摘要指标已从各阶段报告抽取
- [ ] 实际应用 Plan9 语料时，已按规则/路线汇总条件核查与构建、语义、性能证据，并披露待验证项；文档分类未当作实现或测试状态
- [ ] 编译命令与编译产物路径已按第 5.1 节直接获取，填入报告与终端【产物】
- [ ] 已按实际迁移清单导出 patch（含新增未跟踪的 arm64 实现，排除二进制和无关文件），保存到 `$WORK_DIR/reports/migration.patch`，真实索引未改变
- [ ] 二进制文件改动清单已记录到 `$WORK_DIR/reports/binary_changes.txt`
- [ ] 总结报告已生成并保存到 `$WORK_DIR/reports/migration_summary_report.md`
- [ ] 已按「输出要求」（第7节）向用户输出最终回复
