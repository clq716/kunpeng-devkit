# 依赖切换与免检清单更新规范

阶段 3 在执行任何外部库或构建配置切换前，必须先经用户逐项确认并保留回退备份。

## 执行步骤

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" switch --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
  --action plan --dep <依赖名> --kind replace|path|version|skip --target <目标值> --files <受影响文件>
# 用户确认后在工作副本执行修改，随后登记并校验
python3 -B "$SKILL_DIR/scripts/state_manager.py" switch --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
  --action record --dep <依赖名> --result applied --note "<说明>"
python3 -B "$SKILL_DIR/scripts/state_manager.py" switch --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
  --action verify --dep <依赖名>
```

校验失败或构建不通过时，立即运行 `--action rollback --dep <依赖名>` 恢复备份文件。
