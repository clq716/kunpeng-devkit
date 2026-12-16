# 原始源码隔离与补丁交付

全部 6 个阶段始终把 `SOURCE_ROOT` 当作只读输入。依赖切换、扫描、适配、编译、测试和修复均在工作副本 `PROJECT_ROOT="$WORK_DIR/source/$(basename "$SOURCE_ROOT")"` 内执行（副本保留源码目录名，`PROJECT_ROOT` 的目录名即真实项目名）。将该约束传给任何委托工具（如独立 C/C++ 委托）。

## 初始化与续跑

在阶段 1 前以绝对路径运行一次：

```bash
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" init \
  --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
export PROJECT_ROOT="$WORK_DIR/source/$(basename "$SOURCE_ROOT")"
mkdir -p "$WORK_DIR"/{downloads,build,logs,scan}
```

初始副本由源码范围决定：
- 对于 Git 托管项目，只纳入受 Git 版本控制的文件（含工作区对已跟踪文件的未提交修改及已初始化子模块），自动忽略未跟踪目录/文件和被 `.gitignore` 忽略的文件。
- 对于非 Git 目录，按目录遍历纳入工作区文件并排除非项目源码目录。

### 非项目源码目录排除规则
版本库元数据、AI 助手工作目录（含 `.dsh` 等智能体目录）、IDE 状态与依赖缓存目录即使误入 Git 索引也不复制进副本、不参与源码基线摘要、不被任何阶段的源码读取或扫描（Git 项目优先用 `git ls-files` 限定受控文件，非 Git 目录用 `find` prune、`grep --exclude-dir`、`du --exclude`）。

排除清单（由 `scripts/migration_workspace.py` 的 `EXCLUDED_DIRS` 强制执行）：
- 版本库与工具目录：`.git .svn .hg .idea .vscode .vs .zcode .opencode .claude .cursor .codex .continue .codeium .tabnine .windsurf .trae .cline .copilot .roo .augment .agent .gemini .agents .aider .dsh`
- 依赖与缓存目录：`node_modules .venv venv __pycache__ .cache .gradle .tox .pytest_cache .mypy_cache .devcontainer`
- `vendor`、`testdata`、`.gitmodules`、`.github` 属项目内容，不在排除之列；新增排除项时同步修改脚本常量与本清单。

### Git 基线与续跑
副本使用独立 Git 仓库，其初始提交作为本轮差异基线；原始仓库的分支和暂存状态保持原样。

续跑时沿用同一工作副本和 `$WORK_DIR/reports/source_baseline.json`，并先执行下文 `check`。中断重跑按根 `SKILL.md` 检查任务复用，以 `task_id` / `source_root` 在 `$TASKS_ROOT` 下定位原目录；另起迁移时新建 `taskId` 目录。

### 可写目标与路径重绑定
- 执行扫描、生成、切换或构建前，检查符号链接目标、`go.work`、本地 `replace`、构建脚本绝对路径、输出目录、挂载和缓存。
- 需要写入的依赖、子仓库和工具输出一律放到 `WORK_DIR`，从副本解析并重新绑定路径；临时重定位仅用于验证，交付配置保持可移植。
- 运行 Go 命令时指定工作目录内的 `GOCACHE`、`GOMODCACHE` 和项目所需的 `GOWORK`。执行前无法确认写入范围的命令先修正路径。

## 包级检查点

阶段 4 由单 Agent 直接在 `PROJECT_ROOT="$WORK_DIR/source/<源码目录名>"` 内按包串行推进，每完成一包在副本内做一次本地 git commit 作为回退检查点。ABBA 候选树由 `plan9_verify_entries.py scaffold` 建在 `$WORK_DIR/build/verify/abba/<pkg_slug>/trees/` 并保持只读。

## 校验与导出（阶段 6）

最终交付可直接省略 `--path`，由脚本自动对比起始基线收集全部新增、修改与删除的文本文件（测试专用缓存、C 源码须放于工作目录 `$WORK_DIR/build/`，不得放进副本）；也可显式传多个 `--path` 过滤特定文件：

```bash
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" patch \
  --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
```

脚本先校验原始源码的路径、权限和内容摘要，并联动 `state_manager.py` 的门禁校验（迁移目标须全部完成，最终交付严禁使用 `--allow-partial`），再从工作副本起始快照生成 `$WORK_DIR/reports/migration.patch` 并检验可干净应用。二进制变动写入 `binary_files.txt`，子仓库改动单独归档。

`build/csrc` 存在且含文件时，`patch` 同时把 freestanding C 源导出到 `reports/csrc/` 并写 `reports/csrc_manifest.json`（文件哈希、批次清单与再生命令）。c2plan9 内核的 C 不在工作副本里，没有这份清单就无法从交付补丁复现 `*_arm64.s`；存在 c2plan9 入口时，阶段 5 门禁要求 `build/csrc` 有 C 源或清单非空，阶段 6 闭合前必须有非空清单。

嵌套目录下的批次清单逐个登记，再生命令先进入清单所在目录。生成记录（`reports/plan9/<包>/*.build.json`）里位于 C 源目录之外的头文件依赖（如 `build/layout/` 下的布局头）归档到 `reports/csrc/_deps/`，归档的批次清单改用这个目录。阶段 6 闭合前核对可重建性：清单引用的输入、包含目录与生成记录里的依赖都要在归档里且摘要一致，缺失时拒绝闭合。

`--allow-partial` 需显式设置 `KUNPENG_MIGRATION_ALLOW_PARTIAL=1` 才生效，并在 `migration_state.json` 记 `partial_bypass`；带该记录时 `state_manager.py phase --phase 6 --event end` 会拒绝闭合。重新执行不带该参数的 `render` 与 `patch` 且门禁通过后，记录自动清除。

最终输出前再次按基线模式核对原始源码（Git 项目仅核对受版本控制的文件，非 Git 目录按目录遍历范围核对）：

```bash
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" check \
  --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
```

校验不一致时停在异常状态，记录路径和原因，保留用户当前文件，等待处理。成功时交付补丁并记录原始源码校验结果。需要验证或应用补丁时使用独立副本。
