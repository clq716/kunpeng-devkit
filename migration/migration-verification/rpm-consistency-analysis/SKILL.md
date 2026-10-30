---
name: rpm-consistency-analysis
description: 这是 openEuler 软件包跨版本兼容性验证技能，提供 openEuler 仓库 RPM 软件包在目标版本系统上正确安装与功能可用的验证能力，并生成含安装情况与功能测试情况的 Markdown 表格报告。在用户提及 RPM 包兼容性验证、跨版本包测试、源版本包在目标系统可用性测试、生成包兼容性测试报告等场景下触发。适用于需要验证 openEuler 跨版本包兼容性、批量验证仓库包、对比不同版本系统兼容性的场景。
license: MulanPSL-2.0
compatibility: 依赖 Python 3 标准库运行编排脚本；验证目标需为 openEuler 系统并装有 dnf/curl/python3；支持 SSH 直连远端服务器（remote，默认）或本机 QEMU 虚拟机（local_vm）两种验证方式
metadata:
  author: Kunpeng DevKit
---

# openEuler 软件包跨版本兼容性验证

验证源 OS 仓库的 RPM 包能否在目标 OS 上正确安装并通过功能测试，输出 Markdown 表格报告。

## 1. 功能概述

### 1.1 验证能力

- 下载 RPM → 抽取元数据 → 安装 → 逐用例功能测试 → 成功安装的包保留（不卸载），全程自动执行并落盘报告；
- **支持本地 RPM 目录验证**：把本机目录下的 `*.rpm` 直接上传到验证目标安装测试，无需联网抓取仓库包列表（适合验证本地构建/拷贝/收集的包）；
- 生成每包 Markdown 报告与原始 JSON，并支持汇总报告；
- 内建跳过规则，规避源码包、调试包与核心系统类库可能导致的系统破坏。

### 1.2 验证方式

支持两种验证方式，由 `assets/vm_config.yaml` 的 `mode` 字段（或 `OE_VM_MODE` 环境变量）切换：

| 方式 | 说明 |
|---|---|
| `remote`（默认） | SSH 直连一台已装好目标 OS 的服务器验证，无需本机 VM |
| `local_vm` | 在本机启动 QEMU 虚拟机验证，由 `vm_ctl.py` 管理生命周期 |

`remote` 模式支持两种 SSH 认证方式（由 `ssh.key_auth` 或 `OE_VM_KEY_AUTH` 控制）：

| 认证方式 | 说明 |
|---|---|
| `key_auth: true`（默认） | 首次用密码安装公钥到远端，后续密钥认证 + ControlMaster 复用（性能更好） |
| `key_auth: false` | 跳过密钥安装，每次用密码认证（不修改远端 `~/.ssh/authorized_keys`） |

### 1.3 支持版本组合

支持任意 openEuler 版本组合，由 `assets/vm_config.yaml` 的 `source`/`target` 段定义，如 openEuler 22.03 SP4 → 24.03 LTS。`remote` 模式下源仓库（`source.mirror_base`）的架构需与目标服务器一致（如 x86_64 服务器配 x86_64 仓库）。

## 2. 目录结构

```
rpm-consistency-analysis/
├── SKILL.md                 # 本文件
├── prompt.md                # Prompt 模板（7 个常见场景，复制即用）
├── assets/
│   └── vm_config.yaml       # 验证环境配置（SSH/QEMU/镜像源/源OS/目标OS）← 唯一配置来源
├── references/
│   └── package-verify-guide.md  # 详细参考：前置条件、用例模式、排错
├── scripts/
│   ├── vm_config.py         # 配置加载器（标准库 YAML 子集解析 + 环境变量覆盖）
│   ├── vm_ctl.py            # 本机 VM 生命周期管理（start/stop/status/wait-ssh，仅 local_vm）
│   ├── vm_exec.py           # SSH/SCP 执行器（pty 处理密码；key_auth=true 密钥认证，=false 密码直连）
│   ├── remote_runner.py     # 运行于验证目标：下载→安装→测试→保留，输出 JSON
│   ├── verify_all.py        # 全量编排器（按包名去重+分组，report_<包名>.md）
│   ├── verify_all_files.py  # 全量编排器（逐RPM文件，report_<file_stem>.md）
│   ├── verify_local_dir.py  # 本地RPM目录验证编排器（上传本地*.rpm到验证目标，report_<file_stem>.md）
│   ├── fetch_packages.py    # 抓取仓库RPM列表，输出 packages.json
│   ├── catalog_build.py     # 构建RPM元数据目录，输出 catalog.json
│   ├── gen_summary.py       # 汇总报告生成
│   └── test_registry.py     # 测试用例注册表 + 跳过规则 + 分组
└── (报告输出到工作目录下的时间戳目录 reports_YYYYMMDD_HHMM/，见 3.1)
```

## 3. 使用流程

### 3.1 准备阶段

1. **配置验证环境**：编辑 `assets/vm_config.yaml`（`mode`/`source`/`target`/`ssh`/`vm` 段，唯一配置来源），或改用 `OE_VM_*` 环境变量临时覆盖（优先级高于 yaml）。运行 `python3 scripts/vm_config.py` 查看当前生效配置（JSON，含 mode）。
2. **确认验证目标**：remote 模式确认目标服务器开放 SSH 且可达源仓库；local_vm 模式运行 `python3 scripts/vm_ctl.py status` 与 `python3 scripts/vm_ctl.py start --wait` 启动本机 VM（TCG 软模拟启动需 3~5 分钟）。
3. **准备包清单**（首次运行）：

```bash
cd scripts
python3 fetch_packages.py                                  # 在验证目标上抓取，新建时间戳目录并生成 reports_*/packages.json
python3 fetch_packages.py --range 1:50                    # 全量抓取，并记录范围信息 (编排器将截取第 1~50 个软件包)
python3 catalog_build.py /tmp/rpm_list.txt reports_*/catalog.json   # 本机构建元数据目录 (指向本次时间戳目录)
```

### 3.2 执行阶段

按需调用编排器验证全部或指定包（默认复用 `fetch_packages.py` 新建的时间戳目录；`--new-run` 强制新建目录并从上一会话拷贝数据文件）：

```bash
cd scripts
python3 verify_all.py                 # 验证全部待测包（按 (name,arch) 取最新版 + 分组）
python3 verify_all.py atop inotify-tools   # 只验证指定包
python3 verify_all.py --new-run       # 新建时间戳目录，从上一会话拷贝数据文件后验证
python3 verify_all.py --range 1:50    # 截取仓库清单第 1~50 个软件包再构建计划（跳过+拓扑后计划可能超过 50 个）
python3 verify_all.py --range 50:100  # 截取仓库清单第 50~100 个软件包再构建计划
python3 verify_all_files.py           # 逐RPM文件验证（每个RPM独立报告）
python3 verify_local_dir.py           # 验证本地RPM目录（上传本地*.rpm到验证目标后安装测试）
```

**`--range N:M` 参数说明**：全量读取 `packages.json`，但只取按 `name` 排序后的第 N 到第 M 个软件包（1-indexed，含两端）作为候选，再经过跳过规则和依赖拓扑排序构建验证计划。最终计划中包的个数**可能超过 M-N+1**（因分组展开/依赖加入），这是正常的。`--range` 也可从 `packages.json` 的 `range` 字段自动读取（由 `fetch_packages.py --range` 写入），命令行显式指定优先级更高。

**本地 RPM 目录验证**（`verify_local_dir.py`）——把本机目录下的 `*.rpm` 直接上传到验证目标（VM 或远端服务器）安装测试，无需联网抓取仓库包列表。目录来源优先级：环境变量 `OE_LOCAL_DIR` > `assets/vm_config.yaml` 的 `source.local_dir`：

```bash
OE_LOCAL_DIR=/path/to/rpms python3 verify_local_dir.py         # 验证本地目录全部 RPM
python3 verify_local_dir.py atop-2.7.1-4.aarch64               # 只验证指定 file_stem/包名/文件名
python3 verify_local_dir.py --force atop                        # 强制重做指定包
python3 verify_local_dir.py --limit 5                           # 只验证前 5 个未完成包
python3 verify_local_dir.py --range 1:50                        # 截取本地清单第 1~50 个软件包再构建计划
python3 verify_local_dir.py --range 50:100                      # 截取本地清单第 50~100 个软件包再构建计划
python3 verify_local_dir.py --new-run                           # 新建时间戳报告目录
```

本地目录模式同样支持 `remote`（SSH 直连远端服务器）与 `local_vm`（本机 QEMU 虚拟机）两种验证目标，连接配置与其它编排器完全一致。

remote 模式示例（密码直连，不修改远端配置）：

```bash
OE_VM_KEY_AUTH=false OE_VM_HOST=10.0.0.8 OE_VM_PORT=22 OE_VM_USER=root OE_VM_PASS=xxx python3 verify_all.py
```

local_vm 模式示例：

```bash
OE_VM_MODE=local_vm python3 verify_all.py
```

### 3.3 输出阶段

报告输出到**工作目录下的时间戳目录 `reports_YYYYMMDD_HHMM/`**（精确到分，用于区分不同批次的验证结果；而非技能目录）。`fetch_packages.py` 每次抓取新建一个时间戳目录，`verify_all.py` / `verify_all_files.py` / `verify_local_dir.py` / `gen_summary.py` 默认复用该目录；可用 `--new-run` 强制新建目录（并从上一会话拷贝数据文件）。工作目录默认取启动命令继承的 `PWD`，若运行时目录落在 skill 安装目录则回退至用户主目录；可用 `OE_WORK_DIR` 显式指定工作目录，或用 `OE_REPORTS_DIR` 显式指定报告路径：

- `reports_<时间戳>/report_<包名>.md` / `report_<file_stem>.md` — Markdown 报告；
- `reports_<时间戳>/results_<包名>.json` / `results_<file_stem>.json` — 原始 JSON；
- `reports_<时间戳>/report_summary.md` — 汇总报告；
- `reports_<时间戳>/packages.json` / `catalog.json` — 包清单与元数据目录。

逐包验证完成后核对报告完整性；需要汇总时运行 `python3 scripts/gen_summary.py`（默认汇总当前会话目录，`gen_summary.py --dir reports_<时间戳>` 可汇总历史目录）。

## 4. 验证流程（每个目标包）

1. **上传**：编排器把 `scripts/remote_runner.py` 通过 SCP 推到验证目标的 `/tmp`。
2. **获取 RPM**（两种来源，由编排器决定）：
   - **仓库模式**（`verify_all.py` / `verify_all_files.py`）：在验证目标上用 `curl` 从源仓库下载 RPM；
   - **本地目录模式**（`verify_local_dir.py`）：编排器把本地 `*.rpm` 逐个 SCP 上传到验证目标的 `/tmp/oe_verify_local/`，`remote_runner` 跳过下载直接安装本地文件。
3. **远程执行**（`remote_runner.py` 在验证目标上）：
   - （仓库模式）`curl` 下载 RPM 到临时目录；（本地目录模式）直接使用已上传的本地文件；
   - `rpm -qpi`/`rpm -qpR` 抽取元数据（名称/版本/摘要/供应商/依赖）；
   - **源码包（.src.rpm）**：跳过验证，汇总报告列出并标注原因；
   - **普通二进制包**：`dnf install -y <本地rpm>` 安装（依赖由目标 OS 仓库解析），记录退出码/耗时/输出；
   - 依次运行每个测试用例（`sh -c '<cmd>'`，通过条件 = exit 0，支持超时）；
   - 成功安装的包**保留在目标系统上不卸载**（不做 `dnf remove`），以便下游包精确版本依赖（如 yelp-devel 依赖 yelp = 2:3.34.0-1.oe1）直接满足；
   - 输出夹在 `__OE_RESULT_JSON_BEGIN__/END__` 之间的 JSON。
4. **回收**：编排器解析 JSON，立即落盘 Markdown 报告与 JSON（完成一个存一个）。

## 5. 测试用例编写约定

- 在 `scripts/test_registry.py` 的 `SPECIFIC` 字典中按包名 key 增删手写用例，未列入的包由编排器自动生成通用用例。
- 对 RPM 元数据文件清单中包含 `/usr/bin/`、`/usr/sbin/` 等可执行文件的包，优先结合包摘要、RPM 文件清单及可用的帮助/手册信息，利用 LLM 设计有实际功能断言的测试用例，而不只检查 `command -v`。用例须确认该程序确实由待测包提供；需要查命令参数时可先检查 `--help`/`--version` 等只读信息，再确定安全、可重复的输入。
- 将审核后的 LLM 用例加入 `SPECIFIC`，使用与普通手写用例相同的 schema，由编排器在安装成功后执行。通用用例仍作为未注册包的基础回退；LLM 不可用或无法确认安全用法时，不猜测破坏性命令，保留通用检查并注明局限。
- 每个用例的 `cmd` 必须在**通过时返回 exit 0**：用 `grep -q`/`test -f`/`command -v` 等收敛判定，避免依赖人工判读输出。
- 测试命令必须非交互、可重复且无破坏性副作用；不得删除/覆盖用户数据、修改系统配置或启动长期驻留服务。对网络、root 权限、外部服务有依赖的场景应避免或明确隔离。
- 长运行命令加 `timeout N` 并在 `timeout` 字段填秒数。
- 编译类测试：把源码放进 `scripts/tests/`，在 `assets` 字段列出，编排器自动 SCP 上传到验证目标的 `/tmp/oe_verify_assets/`，命令里引用该路径即可。

### 5.1 新增一个包（示例）

```python
{
    "name": "foo",
    "category": "示例类别",
    "description": "foo 工具的用途说明",
    "rpms": ["foo-1.2.3-1.oe2203sp1.aarch64.rpm"],
    "pkg_names": ["foo"],
    "assets": [],
    "tests": [
        {"name": "版本", "cmd": "foo --version 2>&1 | grep -q 'foo'", "timeout": 15},
        {"name": "功能", "cmd": "foo --run-something && test -f /tmp/foo.out", "timeout": 30},
    ],
}
```

### 5.2 三种编排器

| 编排器 | 包来源 | 去重策略 | 报告命名 | 适用场景 |
|---|---|---|---|---|
| `verify_all.py` | 源仓库下载 | 按 (name, arch) 取最新版 + 分组安装 | `report_<包名>.md` | 快速全量验证 |
| `verify_all_files.py` | 源仓库下载 | 逐 RPM 文件独立验证 | `report_<file_stem>.md` | 全版本覆盖验证 |
| `verify_local_dir.py` | **本地 `*.rpm` 上传** | 逐 RPM 文件独立验证 | `report_<file_stem>.md` | 验证本地构建/拷贝的包，无需联网抓包 |

## 6. 核心系统类库处理

### 6.1 核心系统类库包本身 — 跳过（按包名前缀匹配）

若待验证的 RPM 包**本身**属于以下核心系统类库，则跳过验证（源版本包在目标系统上降级/冲突风险高，可能破坏系统）：

- **内核与引导**：`kernel`、`grub2`；
- **核心运行时**：`bash`、`glibc`、`systemd`、`dnf`、`rpm`；
- **编译器工具链**：`libgcc`、`libstdc++`、`libgomp`、`libatomic` 等 OpenMP/OMP 运行时；
- **加密库**：`openssl-libs`；
- **核心系统库**：`libxcrypt`、`libselinux`、`elfutils-libelf`、`pam` 等；
- **OS 核心包**（如 `openEuler-release` 等）：定义 OS 版本/仓库/GPG 密钥，降级会破坏系统标识。

### 6.2 源码包（.src.rpm）— 跳过验证

源码包不含可安装的二进制文件，需 `rpmbuild --rebuild` 编译后才能安装。编译环境复杂且耗时（需安装编译工具链 + BuildRequires），不纳入兼容性验证范围。跳过的源码包在汇总报告中列出并标注原因。

### 6.3 debuginfo / debugsource 包 — 跳过验证

调试符号包仅含调试符号与源码文件（安装到 `/usr/lib/debug/`），不提供可执行功能，无法做有意义的功能测试。跳过的调试包在汇总报告中列出并标注原因。

### 6.4 依赖核心系统类库低版本的包 — 检测提示，不跳过

若待验证的 RPM 包的 `requires` 列表中包含版本特定的核心类库依赖，**不再跳过**，而是输出提示并纳入验证计划，由 `dnf install` 在验证目标上尝试用目标 OS 高版本系统库满足依赖。常见模式：

- Python 3.9 ABI：`python(abi) = 3.9`、`libpython3.9`、`python3.9dist`；
- Perl 5.34 库：`libperl.so.5.34`、`MODULE_COMPAT_5.34`；
- GCC toolset-12：`gcc-toolset-12`（版本锁定）；
- OpenSSL 1.0.x/1.1.x：`libcrypto.so.1.0.0`、`libssl.so.1.0.0`、`libcrypto.so.1.1`；
- LLVM 低版本：`libLLVM-12`、`libLLVM-15`；
- systemd 版本锁定：`libsystemd-shared-249`、`systemd = 249` 等；
- 内核版本锁定：`kernel = 5.10`、`kernel-tools = 5.10`；
- libstdc++ 符号：`GLIBCXX_3.4.29`（目标 OS 的 gcc libstdc++ 向下兼容）。

提示输出：`[note] <包名>: 依赖核心系统类库低版本 (<具体依赖>), 将尝试用目标 OS 高版本系统库验证`。原理：部分高版本系统库向下兼容低版本符号，故不跳过，由 `dnf install` 尝试解析依赖；满足则继续功能测试，无法满足则报告 `install_failed`，与普通依赖处理方法一致。

规则定义在 `scripts/test_registry.py` 中：

- `SKIP_FILENAME`（.src.rpm）与 `SKIP_NAME_KEYWORDS`（debuginfo/debugsource）：跳过源码包和调试包；
- `SKIP_NAME_PREFIXES`：核心系统类库包本身跳过；
- `CORE_DEP_PATTERNS`：依赖检测提示（不跳过）。

跳过的包不会生成 `report_*.md` / `results_*.json`，但在汇总报告（`gen_summary.py` 生成的 `report_summary.md`）的「跳过验证清单」章节中按原因分类列出，每个包标注其跳过原因。

## 7. 报告内容

- **环境信息表**：时间/源OS/目标OS/内核/架构/RPM 版本/包来源（源仓库 URL 或本地目录）/安装与测试方式。
- **总体结论**：安装成功数、功能通过/部分/失败数。
- **汇总表**：序号/包名/版本/架构/类别/安装结果/安装耗时/用例总数/通过/失败/通过率/总体结论。
- **逐包详情**：RPM 元数据 + 主要依赖 + 安装输出摘要 + 功能测试用例表（用例/命令/结果/耗时/输出摘要）。

## 8. 示例

**示例 1：本地 RPM 目录验证**（把本地构建/拷贝的包上传到远端服务器验证）

```bash
# 1. 配置本地 RPM 目录 (OE_LOCAL_DIR 或 assets/vm_config.yaml 的 source.local_dir)
export OE_LOCAL_DIR=/path/to/local/rpms

# 2. 配置验证目标 (远端服务器或本机 VM, 与其它编排器一致)
export OE_VM_HOST=10.0.0.8 OE_VM_PORT=22 OE_VM_USER=root OE_VM_PASS=xxx

# 3. 验证全部本地 RPM
python3 scripts/verify_local_dir.py

# 4. 汇总报告
python3 scripts/gen_summary.py
```

**示例 2：远端服务器验证**（默认方式，从源仓库下载，用远程服务器替换默认配置）：

输入：

```bash
OE_VM_HOST=10.0.0.8 OE_VM_PORT=22 OE_VM_USER=root OE_VM_PASS=xxx python3 scripts/verify_all.py atop inotify-tools
```

输出：

```
reports_20261020_0930/report_atop.md
reports_20261020_0930/report_inotify-tools.md
reports_20261020_0930/results_atop.json
reports_20261020_0930/results_inotify-tools.json
```

## 9. 边界情况

- **本地目录未配置**：运行 `verify_local_dir.py` 时未设 `OE_LOCAL_DIR` 且 yaml 无 `source.local_dir`，提示设置二者之一；目录不存在或其中无 `*.rpm` 时终止。
- **本地 RPM 非合法包**：`rpm -qp` 无法解析的本地文件（如损坏/HTML 下载页）在计划阶段标记异常并跳过。
- **配置不生效 / 连错机器**：运行 `python3 scripts/vm_config.py` 查看生效配置；`OE_VM_*` 环境变量优先级高于 yaml。
- **VM 未启动（仅 local_vm）**：`python3 scripts/vm_ctl.py status` 检查，`start --wait` 启动（TCG 需 3~5 分钟）。
- **remote 连不上服务器**：检查 `ssh` 段（或 `OE_VM_HOST/PORT/USER/PASS`）、网络/防火墙/凭据。
- **key_auth=false 认证失败**：确认远端 sshd 启用密码认证（`PasswordAuthentication yes`），或改用 `key_auth=true`。
- **overall=install_failed**：依赖在目标 OS 不满足，看 `install.stderr` 的 `Error:`/`conflicts`。
- **overall=corrupt**：RPM 完整性校验失败（`rpm -K --nosignature` 报 digest 错误），文件损坏/被篡改/下载截断，重新下载或检查仓库源文件。
- **overall=disk_full**：验证目标磁盘空间不足（下载前预检 `df` vs `Content-Length` 总和），`df -h` 清理临时目录/日志后重试。
- **用例 fail 且 timed_out=true**：命令卡住，在 `cmd` 显式加 `timeout N` 或调大用例 `timeout`。
- 更多排错场景与用例编写模式见 [references/package-verify-guide.md](references/package-verify-guide.md)（前置条件、测试用例命令模板、本机 VM 管理、完整排错表）。

## 10. Prompt 模板

详见 [prompt.md](prompt.md)，包含常见使用场景的 prompt 模板（远端服务器验证、本机 VM、自定义版本、全量批量、本地 RPM 目录验证、密码直连等），直接复制并替换 `<...>` 占位符即可使用。

## 11. 扩展参考

- 跨架构/其它版本：修改 `assets/vm_config.yaml` 的 `source`/`target` 段与 `mirror_base`（需与验证目标架构一致）。
- 切换验证方式：改 `mode: remote` ↔ `local_vm`（或环境变量 `OE_VM_MODE`）。
- 切换 SSH 认证方式：改 `ssh.key_auth: true` ↔ `false`（或环境变量 `OE_VM_KEY_AUTH`）。
- 换虚拟机/改端口/换镜像：直接改 `assets/vm_config.yaml`（`ssh` 段与 `vm` 段），无需改代码。
- 详细设计见 [references/package-verify-guide.md](references/package-verify-guide.md)。
