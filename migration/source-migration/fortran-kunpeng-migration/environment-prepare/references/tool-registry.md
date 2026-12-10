# 机器级工具登记表操作

工具路径统一登记在 `/opt/kunpeng-migration/manifest.json`，避免每个迁移任务重复安装或搜索。

## 常用命令

```bash
# 查看已登记工具与路径有效性
python3 -B "$SKILL_DIR/scripts/tool_registry.py" list --json

# 登记或覆盖单个工具路径（如毕昇 flang、KML 库目录或 ai-migration）
python3 -B "$SKILL_DIR/scripts/tool_registry.py" register --key bisheng_flang --path /opt/bisheng/bin/flang
python3 -B "$SKILL_DIR/scripts/tool_registry.py" register --key kml_dir --path /usr/local/kml/lib
python3 -B "$SKILL_DIR/scripts/tool_registry.py" register --key ai_migration --path /opt/kunpeng-migration/tools/ai-migration/ai-migration
```

## 权限不足降级

无 `/opt/kunpeng-migration` 写权限时，可通过 `--manifest "$WORK_DIR/manifest.json"` 写入任务目录，或提示运维先创建可写目录并登记一次。
