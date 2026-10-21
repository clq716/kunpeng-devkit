# AI Migration Tool 获取与调用

> **范围**：本文件描述阶段 4 扫描前如何定位、下载和验证 Linux-Kunpeng 版 AI Migration Tool，以及工具就绪后的命令入口。源码扫描能力已集成在 `ai-migration` 中，无需额外下载扫描组件。

## 1. 调用边界

统一保存可执行文件所在目录：

```bash
AI_MIGRATION_BIN="${AI_MIGRATION_DIR}/ai-migration"
```

后续使用 `"$AI_MIGRATION_BIN" ...` 调用。只有当前目录已经切换到 `AI_MIGRATION_DIR` 时才能写 `./ai-migration`；Skill 不依赖当前目录，因此统一使用带目录的路径。

## 2. 本地定位

按以下顺序查找：

1. 用户提供的 `AI_MIGRATION_DIR/ai-migration`。
2. `$WORK_DIR/DevKit-AI-Migration-Tool-*-Linux-Kunpeng/ai-migration`；存在多个版本时按版本号降序选择最高版本。

本地定位使用 `*` 通配，不要求已安装版本与默认下载版本一致。

## 3. 默认下载

本地定位失败时，先使用同名环境变量或以下默认值自动尝试一次：

```bash
AI_MIGRATION_TOOL_VERSION="${AI_MIGRATION_TOOL_VERSION:-26.2.T5}"
AI_MIGRATION_TOOL_DOWNLOAD_BASE="${AI_MIGRATION_TOOL_DOWNLOAD_BASE:-https://kunpeng-repo.obs.cn-north-4.myhuaweicloud.com/Kunpeng%20DevKit}"
ARCHIVE="DevKit-AI-Migration-Tool-${AI_MIGRATION_TOOL_VERSION}-Linux-Kunpeng.tar.gz"
URL="${AI_MIGRATION_TOOL_DOWNLOAD_BASE}/Kunpeng%20DevKit%20${AI_MIGRATION_TOOL_VERSION}/${ARCHIVE}"

mkdir -p "$WORK_DIR/downloads"
curl -fL --retry 2 --connect-timeout 30 \
  "$URL" -o "$WORK_DIR/downloads/$ARCHIVE"
tar -xzf "$WORK_DIR/downloads/$ARCHIVE" -C "$WORK_DIR"
```

`AI_MIGRATION_TOOL_VERSION` 仅用于拼装默认下载 URL。直链下载、解压或校验失败后停止自动流程，说明失败原因和影响，再让用户选择提供已有路径、确认重试/手动下载或中止。手动下载入口：`https://kunpeng-community.rnd.huawei.com/zh/developer/devkit/downloadNew`，选择 `Linux-Kunpeng` 工具包。

## 4. 校验与持久化

```bash
AI_MIGRATION_BIN=$(find "$WORK_DIR" -maxdepth 3 -type f \
  -path '*/DevKit-AI-Migration-Tool-*-Linux-Kunpeng/ai-migration' 2>/dev/null \
  | sort -Vr | head -1 || true)
[[ -n "$AI_MIGRATION_BIN" ]] || exit 1

AI_MIGRATION_DIR=$(dirname "$AI_MIGRATION_BIN")
chmod +x "$AI_MIGRATION_BIN" 2>/dev/null || true
"$AI_MIGRATION_BIN" porting src-mig --help

export AI_MIGRATION_DIR
mkdir -p "$WORK_DIR/reports"
printf 'AI_MIGRATION_DIR=%q\nAI_MIGRATION_BIN=%q\n' \
  "$AI_MIGRATION_DIR" "$AI_MIGRATION_BIN" \
  > "$WORK_DIR/reports/ai_migration_path.txt"
```

若后续步骤运行在新的 shell 中，先执行：

```bash
source "$WORK_DIR/reports/ai_migration_path.txt"
```

## 5. 工具包命令

| 能力 | 命令 | 作用 |
| --- | --- | --- |
| 源码扫描 | `"${AI_MIGRATION_DIR}/ai-migration" porting src-mig -i "$PROJECT_ROOT" -b <BUILD_SYSTEM> -r all -np <THREADS> -o "$DEVKIT_REPORT_DIR"` | 直接扫描 C/C++ 源码并生成报告；无需先执行下载命令 |
| 报告汇总 | `"${AI_MIGRATION_DIR}/ai-migration" source-migration scan "$DEVKIT_REPORT_DIR" --work-dir "$WORK_DIR"` | 生成 `summary.txt` 和 `reports/devkit_summary.json` |
| 摘要读取 | `"${AI_MIGRATION_DIR}/ai-migration" source-migration read-summary <FIELD> [CATEGORY] --work-dir "$WORK_DIR"` | 按字段读取摘要或判断 Rule 类别 |
| KSL 安装 | `"${AI_MIGRATION_DIR}/ai-migration" source-migration install-ksl --work-dir "$WORK_DIR"` | 按需安装并验证 KSL，写入 `reports/ksl_path.txt` |

完整参数和退出码以 [source-migration-scan.md](../source-migration-scan.md) 4.1.1.2、4.1.3、4.1.4 和 4.2.0 为准。
