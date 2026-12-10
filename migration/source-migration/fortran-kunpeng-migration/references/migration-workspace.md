# 原始源码隔离与补丁交付

全部 6 个阶段始终把 `SOURCE_ROOT` 当作只读输入。转码、扫描、源码改写、构建和测试均在工作副本 `PROJECT_ROOT="$WORK_DIR/source"` 内执行。

## 1. 初始化与排除目录

- Git 托管项目仅纳入受版本控制的文件；非 Git 目录按目录遍历复制并排除非项目源码目录。
- `scripts/migration_workspace.py` 的 `EXCLUDED_DIRS` 强制排除 `.git`、`.svn`、`.hg`、IDE 状态目录、AI 助手工作目录与缓存目录。
- `BINARY_SUFFIXES` 额外覆盖 `.mod`、`.smod`、`.obj`、`.lib`、`.pdb`、`.exe`、`.dll`、`.so`、`.a`、`.o`。

## 2. 续跑与副本检查点

- 副本内置独立 Git 仓库，初始提交代表本轮基线；原始仓库分支与工作区保持不变。
- 阶段 4 每修复完成一个模块或一类依赖即在 `PROJECT_ROOT` 内做一次本地 git commit 检查点，禁止子 Agent 并发写同一副本。

## 3. 校验与导出（阶段 6）

```bash
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" check --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" patch --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
```

- `patch` 先校验 `SOURCE_ROOT` 与起始基线逐字节一致，并联动 `state_manager.py` 门禁校验，再生成 `$WORK_DIR/reports/migration.patch` 并用 `git apply --check` 验证可干净应用；二进制变动写入 `reports/binary_files.txt`。
- `--allow-partial` 仅在设置 `KUNPENG_MIGRATION_ALLOW_PARTIAL=1` 时允许导出草稿补丁，并在 `migration_state.json` 记录 `partial_bypass`；带该记录时 `phase --phase 6 --event end` 会拒绝闭合。
