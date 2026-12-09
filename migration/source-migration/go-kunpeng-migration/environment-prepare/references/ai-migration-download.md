# AI Migration Tool 下载与安装

> 阶段 1 的 `tool_installer.py` 在 `preflight.json` 的 `ai_migration_required == true` 且未探测到 `ai-migration` 时，按 [tool-sources.json](../assets/tool-sources.json) 自动下载、安装到 `/opt/kunpeng-migration/tools/ai-migration/` 并登记 `ai_migration`。
> 本页是自动安装失败、离线预下载或手动补装时的操作步骤；扫描命令见 [source-migration-scan/SKILL.md](../../source-migration-scan/SKILL.md)。

## 1. 资产与来源

| 项 | 值 |
| :--- | :--- |
| 版本 | `26.2.RC1`（钉死；换版本先列目录确认，不写「最新版」） |
| 资产名 | `DevKit-AI-Migration-Tool-26.2.RC1-Linux-Kunpeng.tar.gz` |
| 直链 | `https://kunpeng-repo.obs.cn-north-4.myhuaweicloud.com/Kunpeng%20DevKit/Kunpeng%20DevKit%2026.2.RC1/DevKit-AI-Migration-Tool-26.2.RC1-Linux-Kunpeng.tar.gz` |
| 架构 | 只核实了 `Linux-Kunpeng`（aarch64） |
| 校验 | 镜像未发布校验和，下载后自行 `sha256sum` 留档 |

`tool-sources.json` 是唯一的下载源清单；阶段 4 不再自行下载，直接用阶段 1 登记的 `ai_migration` 路径。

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

## 4. 阶段 4 的使用边界

阶段 4 只取阶段 1 登记的 `ai_migration` 路径并校验 `porting src-mig --help`，扫描命令见 [source-migration-scan/SKILL.md](../../source-migration-scan/SKILL.md) 第 1 节；本 Skill 不再自带定位/下载脚本。独立 C/C++ 的扫描与适配由 `cpp-kunpeng-migration` 负责。

## 5. x86 主机

已核实的资产只有 `Linux-Kunpeng`。x86 主机不要拿 aarch64 包硬跑；无可用环境时跳过扫描并登记 `env_ai_migration=skip_ai_migration`，改为手工静态排查（存在漏检风险）。
