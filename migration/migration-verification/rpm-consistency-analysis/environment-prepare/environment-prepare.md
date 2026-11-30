# 阶段 1：环境检测与准备

本阶段用于检测本机工具、验证目标环境与 RPM 来源，确认具备执行 RPM 跨版本兼容性验证的条件，并输出环境检测报告与待确认项清单。

**执行方式**：
- 作为 rpm-consistency-analysis 主 Skill 的阶段 1 子 Skill 调用，由主 agent 以子 agent 模式拉起执行（调用方式见主 SKILL 文末「调起约定与跨助手适配」）。当用户只需检查验证环境、查看生效配置或启动本机 VM 时，也可直接调用本子 Skill。
- **子 agent 边界**：子 agent **不向用户提问**，检测到的冲突项按「子 agent 待确认项输出契约」写入 `$WORK_DIR/reports/stage_1_pending_items.md`，由主 agent 在阶段 3 统一提问。

**输入参数**：

本子 Skill 接收以下三个路径/来源变量作为输入：

- `<源 RPM 仓库 URL 或本地 RPM 目录绝对路径>` -> `PACKAGE_SOURCE`（仓库模式为 `mirror_base`，本地目录模式为目录绝对路径）
- `<工作目录绝对路径>` -> `WORK_DIR`
- `<skill目录绝对路径>` -> `SKILL_DIR`（rpm-consistency-analysis skill 目录）

- `SKILL_DIR`：本 skill 自知（rpm-consistency-analysis 目录 = 本子 skill 目录的上一层）。
- `PACKAGE_SOURCE`、`WORK_DIR`：主 agent 调用时由主 agent 传入；独立调用时优先从用户提示词取，未提供则向用户提问获取。

# 使用流程

## 1. 检测本机工具

在本机执行（验证编排脚本只依赖 Python 标准库）：

```bash
python3 -V && ssh -V && command -v scp
command -v rpm || echo "本机未安装 rpm 客户端"     # 仅 packages.py catalog 需要
python3 "$SKILL_DIR/scripts/vm_config.py" | grep '"mode"'   # 为 local_vm 时再检测 QEMU
command -v qemu-system-aarch64 || echo "本机未找到 QEMU"     # 仅 local_vm 模式需要（二进制名以 vm.qemu_bin 为准）
```

| 工具 | 用途 | 缺失时 |
|---|---|---|
| `python3` / `ssh` / `scp` | 运行编排脚本、连接验证目标 | 无法执行验证，写入待确认项 |
| `qemu-system-aarch64`（仅 `local_vm`） | 启动本机 VM（`vm.qemu_bin`） | 写入待确认项（安装 QEMU / 改用 remote） |
| `rpm`（仅仓库模式可选） | `packages.py catalog` 读取 RPM Header 构建元数据目录 | 可不处理：缺少 `catalog.json` 时编排器把通用用例退化为最小集，记入报告 |

## 2. 读取生效配置

```bash
mkdir -p "$WORK_DIR/reports" "$WORK_DIR/logs"
python3 "$SKILL_DIR/scripts/vm_config.py" > "$WORK_DIR/reports/vm_effective_config.json"
```

输出为 JSON，含 `mode` / `source` / `target` / `ssh` / `ssh_key_auth` / `vm` / `mirror_base` / `local_dir`。配置的唯一来源是 `assets/vm_config.yaml`，`OE_VM_*` 环境变量临时覆盖且优先级更高。两种验证方式（`mode`）：

| 方式 | 说明 |
|---|---|
| `remote`（默认） | SSH 直连一台已装好目标 OS 的服务器验证，无需本机 VM |
| `local_vm` | 在本机启动 QEMU 虚拟机验证，由 `vm.py` 管理生命周期 |

`remote` 模式支持两种 SSH 认证方式（`ssh.key_auth` 或 `OE_VM_KEY_AUTH`）：

| 认证方式 | 说明 |
|---|---|
| `key_auth: true`（默认） | 首次用密码安装公钥到远端，后续密钥认证 + ControlMaster 复用（性能更好）；**会修改远端 `~/.ssh/authorized_keys`** |
| `key_auth: false` | 跳过密钥安装，每次用密码认证（不修改远端配置） |

版本组合由 `source` / `target` 段定义（如 openEuler 22.03 LTS SP4 → 24.03 LTS），支持任意 openEuler 版本组合。

## 3. 启动本机 VM（仅 local_vm）

```bash
python3 "$SKILL_DIR/scripts/vm.py" status
python3 "$SKILL_DIR/scripts/vm.py" start --wait    # TCG 软模拟启动需 3~5 分钟
```

`status` 显示未运行时执行 `start --wait`；启动失败或超时写入待确认项，不反复重启。

## 4. 检测验证目标

对验证目标做只读探测（不安装软件、不删除文件）。`remote` 模式加 `OE_VM_KEY_AUTH=false` 用密码直连探测，避免在本阶段改动远端 `authorized_keys`；`local_vm` 模式直接运行：

```bash
cd "$SKILL_DIR/scripts"
OE_VM_KEY_AUTH=false python3 vm.py exec "cat /etc/os-release; uname -m; df -h /tmp /var; command -v dnf curl python3" \
  | tee "$WORK_DIR/logs/stage1_target_probe.log"
```

检查项：

| 检查项 | 判定 |
|---|---|
| SSH 连通 | 命令有正常输出；认证失败/超时 → 待确认项 |
| 目标 OS | `/etc/os-release` 的 `ID` 为 `openEuler`，记录版本名 |
| 架构 | `uname -m`；**仓库模式下须与源仓库 `mirror_base` 路径中的架构段一致**（如 x86_64 服务器配 x86_64 仓库），不一致 → 待确认项 |
| 基础工具 | `dnf` / `curl` / `python3` 均存在，缺失 → 待确认项 |

## 5. 检查 RPM 来源

- **仓库模式**（`PACKAGE_SOURCE` 为 URL）：在验证目标上执行 `curl -sI --connect-timeout 15 <mirror_base>` 确认可达；不可达 → 待确认项。
- **本地目录模式**（`PACKAGE_SOURCE` 为目录）：目录存在且含 `*.rpm`；来源优先级为环境变量 `OE_LOCAL_DIR` > `assets/vm_config.yaml` 的 `source.local_dir`，二者均未配置、目录不存在或无 `*.rpm` → 待确认项。此模式无需验证目标联网抓包。

## 6. 检查验证目标磁盘空间

以第 4 节 `df -h /tmp` 的结果为准（RPM 下载到 `/tmp` 后安装）。建议阈值：

| 来源 | 估算 |
|---|---|
| 仓库模式 | 最低 10 GB（包总量在阶段 2 取得清单后再核对一次） |
| 本地目录模式 | 目录总大小 × 2（上传 + 安装解压），最低 10 GB |

可用空间低于阈值时写入待确认项，**严禁**自行删除验证目标上的文件释放空间。

## 7. 生成环境检测报告

汇总第 1-6 节结果，写入 `$WORK_DIR/reports/environment_check_report.md`，结构：

```
# 环境检测报告
## 1. 本机工具        （python3 / ssh / scp / qemu / rpm 及版本）
## 2. 生效配置        （mode / source / target / ssh / key_auth，注明是否被 OE_VM_* 覆盖）
## 3. 验证目标        （主机:端口 / OS / 架构 / dnf·curl·python3）
## 4. RPM 来源        （仓库 URL 及架构 / 本地目录及 rpm 数量）
## 5. 磁盘空间        （/tmp 可用 / 建议阈值 / 是否充足）
## 6. 结论            （是否具备验证条件）+ 待确认项数量
```

---

## 输出要求（硬性约束）

1. **必须**将环境检测报告写入 `$WORK_DIR/reports/environment_check_report.md`
2. **必须**将待确认项写入 `$WORK_DIR/reports/stage_1_pending_items.md`
3. 即使无待确认项，也必须写入文件并标注"无待确认项"
4. **严禁**向用户提问（你没有向用户提问的权限，需用户决策的项一律写入待确认项文件，由主 agent 在阶段 3 统一提问）
5. **严禁**在验证目标上安装/卸载软件、删除文件或改写配置（你只做检测和报告；`remote` 模式探测一律加 `OE_VM_KEY_AUTH=false`）
6. 完成后，在你的最终回复中输出：
   - 环境检测结论（是否具备验证条件）
   - 验证方式（remote / local_vm）与认证方式
   - 待确认项数量
   - 报告文件路径

## 待确认项格式

每条待确认项为一个 YAML 代码块，`id` 以 `env_` 为前缀：

```yaml
- id: env_<名称>            # 如 env_ssh_unreachable
  category: 环境检测
  question: "<具体问题，面向非专业用户：说明检测到什么、对验证的影响>"
  options:
    - id: <选项id>
      label: "<选项标签>"
      description: "<选择后的后果>"
  context: "<决策依据：检测到的现状数据>"
```

填写示例：

```yaml
- id: env_ssh_unreachable
  category: 环境检测
  question: "无法通过 SSH 连接到验证目标 10.0.0.8:22（RPM 包要安装到这台机器上做测试）。请检查网络、防火墙与账号密码。如何处理？"
  options:
    - id: fixed
      label: "我已修正连接信息，重新检测（推荐）"
      description: "重新执行本阶段检测"
    - id: abort
      label: "中止"
      description: "终止验证流程"
  context: "ssh 10.0.0.8:22 连接超时（30s）；当前 ssh.host=10.0.0.8 ssh.port=22"
```

**待确认项场景**（每个冲突项 = 一条待确认项）：

| 检测场景 | 问题示例 |
|---|---|
| 验证目标 SSH 连不上 | `"无法通过 SSH 连接到验证目标 <host:port>（RPM 包要安装到这台机器上做测试）。如何处理？"` 选项：已修正，重新检测（推荐） / 中止 |
| 目标机缺少 dnf/curl/python3 | `"验证目标缺少 <工具>（验证脚本靠它在目标机上安装 RPM 并执行测试）。是否在目标机上安装？"` 选项：自动安装（推荐） / 中止 |
| 目标机非 openEuler 或架构与源仓库不一致 | `"源 RPM 仓库是 <arch1> 架构的包，验证目标是 <arch2> 架构，架构不一致的包无法安装。如何处理？"` 选项：更换为 <arch2> 架构的源仓库（推荐） / 更换验证目标 / 中止 |
| 源仓库不可达 | `"验证目标无法访问源 RPM 仓库 <URL>（验证时需要从这个地址下载 RPM）。如何处理？"` 选项：配置代理或更换镜像后重新检测（推荐） / 中止 |
| 本地目录未配置或无 *.rpm | `"本地 RPM 目录 <dir> 不存在或其中没有 .rpm 文件。请提供正确的目录。"` 选项：使用新目录 / 中止 |
| key_auth=true 且本机公钥尚未写入目标 | `"当前 SSH 为密钥认证模式，首次运行会把本机公钥写入验证目标的 ~/.ssh/authorized_keys（之后连接更快）。是否允许？"` 选项：允许（推荐） / 改用密码直连（不修改目标机） |
| local_vm 模式本机无 QEMU | `"本机未找到 QEMU（用来在本机启动虚拟机做验证）。如何处理？"` 选项：安装 QEMU（推荐） / 改用 remote 模式 / 中止 |
| local_vm 启动失败 | `"本机虚拟机启动失败（<原因>）。如何处理？"` 选项：重试启动（推荐） / 中止 |
| 磁盘可用空间低于阈值 | `"验证需要在验证目标上下载并安装 RPM 包，当前 /tmp 可用 X GB，建议至少 Y GB，空间不足会中途失败。如何处理？"` 选项：清理后重新检测（推荐） / 更换验证目标 / 中止 |
| 全部检查通过 | 文件标注"无待确认项"（key_auth=true 的公钥写入项仍需保留） |

## 快速检查清单

阶段 1 完成后，确认以下所有项均已完成：

- [ ] 本机 `python3` / `ssh` / `scp` 已检测（local_vm 模式含 QEMU）
- [ ] `vm_config.py` 生效配置已保存到 `$WORK_DIR/reports/vm_effective_config.json`
- [ ] local_vm 模式下 VM 状态已确认 / 已启动
- [ ] 验证目标 SSH、OS、架构、dnf/curl/python3 已探测并记录
- [ ] RPM 来源（仓库 URL 可达 + 架构一致 / 本地目录含 *.rpm）已检查
- [ ] 验证目标磁盘空间已对照阈值检查
- [ ] 环境检测报告已写入 `$WORK_DIR/reports/environment_check_report.md`
- [ ] 待确认项已写入 `$WORK_DIR/reports/stage_1_pending_items.md`（无则标注"无待确认项"）
- [ ] 未向用户提问、未修改验证目标

现在开始执行阶段 1 环境检测。
