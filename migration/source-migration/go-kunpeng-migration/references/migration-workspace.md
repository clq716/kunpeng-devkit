# 原始源码隔离与补丁交付

全部 7 个阶段始终把 `SOURCE_ROOT` 当作只读输入。依赖切换、扫描、适配、编译、测试和修复均在 `PROJECT_ROOT="$WORK_DIR/source"` 或工作目录内独立副本中执行。将该约束传给任何子 agent 和委托工具。

## 初始化与续跑

在 阶段 1 前以绝对路径运行一次：

```bash
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" init \
  --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
export PROJECT_ROOT="$WORK_DIR/source"
mkdir -p "$WORK_DIR"/{downloads,build,logs,devkit}
```

初始副本包含原始工作区的文件、未提交改动、未跟踪文件和忽略文件。

### 非项目源码目录排除规则
版本库元数据、AI 助手工作目录、IDE 状态与依赖缓存目录不复制进副本、不参与源码基线摘要、不被任何阶段的源码读取或扫描（`find` 一律 prune、`grep` 加 `--exclude-dir`、`du` 加 `--exclude`）。

排除清单（由 `scripts/migration_workspace.py` 的 `EXCLUDED_DIRS` 强制执行）：
- 版本库与工具目录：`.git .svn .hg .idea .vscode .vs .zcode .opencode .claude .cursor .codex .continue .codeium .tabnine .windsurf .trae .cline .copilot .roo .augment .agent .gemini .agents .aider`
- 依赖与缓存目录：`node_modules .venv venv __pycache__ .cache .gradle .tox .pytest_cache .mypy_cache .devcontainer`
- `vendor`、`testdata`、`.gitmodules`、`.github` 属项目内容，不在排除之列；新增排除项时同步修改脚本常量与本清单。

### Git 基线与续跑
副本使用独立 Git 仓库，其初始提交作为本轮差异基线；原始仓库的分支和暂存状态保持原样。

续跑时沿用同一副本和 `$WORK_DIR/reports/source_baseline.json`，并先执行下文 `check`。中断重跑按主控 `SKILL.md` 检查任务复用，以 `task_id` / `source_root` 在 `$TASKS_ROOT` 下定位原目录；另起迁移时新建 `taskId` 目录。

### 可写目标与路径重绑定
- 执行扫描、生成、切换或构建前，检查符号链接目标、`go.work`、本地 `replace`、构建脚本绝对路径、输出目录、挂载和缓存。
- 需要写入的依赖、子仓库和工具输出一律放到 `WORK_DIR`，从副本解析并重新绑定路径；临时重定位仅用于验证，交付配置保持可移植。
- 运行 Go 命令时指定工作目录内的 `GOCACHE`、`GOMODCACHE` 和项目所需的 `GOWORK`。执行前无法确认写入范围的命令先修正路径。

## 并行 Worker 工作树（阶段 5 按包并行）

当多个独立 Go 包在 阶段 5 并发推进时，基于 `PROJECT_ROOT="$WORK_DIR/source"` 的独立 Git 仓库按包分配轻量 worktree（共享对象库与 `GOCACHE`）：

```bash
# 1. 创建独占 worktree（$WORK_DIR/wt/<worker_id>）
WORKER_TREE=$(python3 -B "$SKILL_DIR/scripts/migration_workspace.py" wt-add \
  --source "$SOURCE_ROOT" --work-dir "$WORK_DIR" --name "$WORKER_ID")

# 2. Worker 验证完成后干净合入并删除 worktree（冲突时立即报错保留现场）
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" wt-merge \
  --source "$SOURCE_ROOT" --work-dir "$WORK_DIR" --name "$WORKER_ID"

# 3. 异常残留或 阶段 6 回归前统一清理
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" wt-clean \
  --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
```

ABBA 候选树由 `plan9_verify_entries.py scaffold` 建在 `$WORK_DIR/build/verify/abba/<worker_id>/trees/`，只读，且不得放进 `$WORK_DIR/wt/`（该目录非空时 `patch` 拒绝导出）。

## 校验与导出（阶段 7）

最终交付可直接省略 `--path`，由脚本自动对比起始基线收集全部新增、修改与删除的文本文件（测试专用缓存、C 源码须放于工作目录 `$WORK_DIR/build/`，不得放进副本）；也可显式传多个 `--path` 过滤特定文件：

```bash
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" patch \
  --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
```

脚本先校验原始源码的路径、权限和内容摘要，并联动 `state_manager.py` 的门禁校验（迁移目标须全部完成，最终交付严禁使用 `--allow-partial`），再从临时副本起始快照生成 `$WORK_DIR/reports/migration.patch` 并检验可干净应用。二进制变动写入 `binary_files.txt`，子仓库改动单独归档。

最终输出前再次核对原始源码，包括未跟踪文件和忽略文件：

```bash
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" check \
  --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
```

校验不一致时停在异常状态，记录路径和原因，保留用户当前文件，等待处理。成功时交付补丁并记录原始源码校验结果。需要验证或应用补丁时使用独立副本。
