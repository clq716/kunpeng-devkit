# AI Migration Tool 下载与安装

> 阶段 1 的 `tool_installer.py` 在 `preflight.json` 的 `ai_migration_required == true` 且未探测到 `ai-migration` 时，按 [tool-sources.json](../assets/tool-sources.json) 自动下载、安装到 `/opt/kunpeng-migration/tools/ai-migration/` 并登记 `ai_migration`。本页是自动安装失败、离线预下载或手动补装时的操作步骤；扫描命令见 [source-migration-scan/SKILL.md](../../source-migration-scan/SKILL.md)。

## 1. 资产与来源

| 项 | 值 |
| :--- | :--- |
| 版本 | `26.2.RC1`（钉死；换版本先列目录确认，不写「最新版」） |
| 资产名 | `DevKit-AI-Migration-Tool-26.2.RC1-Linux-Kunpeng.tar.gz` |
| 直链 | `https://kunpeng-repo.obs.cn-north-4.myhuaweicloud.com/Kunpeng%20DevKit/Kunpeng%20DevKit%2026.2.RC1/DevKit-AI-Migration-Tool-26.2.RC1-Linux-Kunpeng.tar.gz` |
| 架构 | 只核实了 `Linux-Kunpeng`（aarch64） |
| 校验 | 镜像未发布校验和，下载后自行 `sha256sum` 留档 |

同一份 `download_url` 记录在 [migration-tools.json](../../source-migration-scan/assets/migration-tools.json)，阶段 1 自动安装与阶段 4 定位下载必须用同一资产。

## 2. 手动安装与登记

```bash
AI_HOME=/opt/kunpeng-migration/tools/ai-migration
AI_URL="https://kunpeng-repo.obs.cn-north-4.myhuaweicloud.com/Kunpeng%20DevKit/Kunpeng%20DevKit%2026.2.RC1/DevKit-AI-Migration-Tool-26.2.RC1-Linux-Kunpeng.tar.gz"
sudo mkdir -p "$AI_HOME" && cd "$AI_HOME"
sudo curl -fL --retry 2 --connect-timeout 30 "$AI_URL" -o ai-migration.tar.gz
sudo tar -xzf ai-migration.tar.gz
AI_BIN=$(find "$AI_HOME" -maxdepth 4 -type f -name ai-migration | head -1)
sudo chmod +x "$AI_BIN"
python3 -B "$SKILL_DIR/scripts/tool_registry.py" register --key ai_migration --path "$AI_BIN"
```

## 3. 验证

```bash
uname -m && file "$AI_BIN"              # 期望 ELF 64-bit LSB executable, ARM aarch64
"$AI_BIN" porting src-mig --help        # 通过才算可用
```

`porting src-mig --help` 失败时依次排查：包完整性（`ls -la`）、解压目录结构、`file` 架构、可执行权限。仍失败按 [exception-handling.md](../../references/exception-handling.md) 处理，不得改用其他扫描器。登记后重跑 `preflight_scan.py … --stage-reports 1 --summary` 刷新 `preflight.json`。

## 4. 阶段 4 的定位顺序

`source-migration-scan/scripts/ai_migration_tool.sh --work-dir "$WORK_DIR"` 依次查找：

1. `--tool-dir <目录>` 或 `--archive <压缩包>`：用户提供的包，保存到 `/opt/kunpeng-migration/tools` 并校验。
2. 机器级登记表 `/opt/kunpeng-migration/manifest.json` 的 `ai_migration`（阶段 1 自动安装后登记的路径）。
3. `/opt/kunpeng-migration/tools`（多版本取最高，查找深度 3 层）。
4. `$WORK_DIR`。
5. [migration-tools.json](../../source-migration-scan/assets/migration-tools.json) 的 `download_url` 直链下载到 `$WORK_DIR/downloads` 并解压。

校验方式同样是 `ai-migration porting src-mig --help`，通过后写 `$WORK_DIR/reports/ai_migration_path.txt`（`AI_MIGRATION_DIR`、`AI_MIGRATION_BIN`）。退出码：`0` 就绪、`2` 参数错误、`3` 本地未找到（`--no-download`）、`4` 下载失败、`5` 写入或解压失败、`6` 校验失败。

失败时向用户提问（提供路径 / 重试或手动下载 / 中止），门户链接用可点击 Markdown：[DevKit 下载门户](https://kunpeng-community.rnd.huawei.com/zh/developer/devkit/downloadNew)。`--no-download` 只查本地，不联网。

## 5. x86 主机

已核实的资产只有 `Linux-Kunpeng`。x86 主机不要拿 aarch64 包硬跑；无可用环境时跳过扫描并登记 `env_ai_migration=skip_ai_migration`，改为手工静态排查（存在漏检风险）。
