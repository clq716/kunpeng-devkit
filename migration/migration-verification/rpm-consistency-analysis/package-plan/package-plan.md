# 阶段 2：包清单获取与依赖分析

本阶段用于获取待验证的 RPM 包清单与元数据，应用跳过规则，识别依赖核心系统类库低版本的包，形成验证计划。

**执行方式**：
- 作为 rpm-consistency-analysis 主 Skill 的阶段 2 子 Skill 调用，由主 agent 以子 agent 模式拉起执行（调用方式见主 SKILL 文末「调起约定与跨助手适配」）。当用户只需抓取仓库包清单或构建元数据目录时，也可直接调用本子 Skill。
- **子 agent 边界**：子 agent **不向用户提问**，需用户决策的项写入 `$WORK_DIR/reports/stage_2_pending_items.md`，由主 agent 在阶段 3 统一提问。

**前置条件**：阶段 1 环境检测通过，验证目标可达、源仓库可达或本地目录就绪。

**输入参数**：

本子 Skill 接收以下三个路径/来源变量作为输入：

- `<源 RPM 仓库 URL 或本地 RPM 目录绝对路径>` -> `PACKAGE_SOURCE`
- `<工作目录绝对路径>` -> `WORK_DIR`
- `<skill目录绝对路径>` -> `SKILL_DIR`（rpm-consistency-analysis skill 目录）

- `SKILL_DIR`：本 skill 自知（rpm-consistency-analysis 目录 = 本子 skill 目录的上一层）。
- `PACKAGE_SOURCE`、`WORK_DIR`：主 agent 调用时由主 agent 传入；独立调用时优先从用户提示词取，未提供则向用户提问获取。
- `REPORTS_DIR`（批次报告目录）：主 agent 传入，默认 `$WORK_DIR/reports/batch_1`。

# 使用流程

## 0. 固定报告目录

所有脚本统一通过环境变量指向本任务的批次目录（`vm_config.resolve_reports_dir()` 在 `OE_REPORTS_DIR` 为绝对路径时直接使用，不读写会话标记文件）：

```bash
REPORTS_DIR="${REPORTS_DIR:-$WORK_DIR/reports/batch_1}"
export OE_WORK_DIR="$WORK_DIR" OE_REPORTS_DIR="$REPORTS_DIR"
mkdir -p "$REPORTS_DIR"
cd "$SKILL_DIR/scripts"
```

> 需要开启新批次（历史版本中的 `--new-run`）时，改为切换到新的 `batch_<N>` 目录后重新执行本阶段第 1-2 节：`--new-run` 在设置了 `OE_REPORTS_DIR` 时不会新建目录（只会在工作目录下查找 `reports_*` 历史目录并拷贝数据文件），本流程不使用该参数。

## 1. 获取包清单

**仓库模式**（`verify.py` 的 `all` / `files` 子命令的包来源）——在验证目标上抓取源 OS 仓库的 RPM 列表：

```bash
python3 packages.py fetch                    # 新建/写入 $REPORTS_DIR/packages.json（每个 (包名,架构) 取最新版并标注是否跳过）
python3 packages.py fetch --range 1:50       # 全量抓取，并把范围信息写入 packages.json 的 range 字段
python3 packages.py fetch --all-versions     # 不去重，保留每个 RPM 文件（配合 verify.py files）
python3 packages.py fetch --subdir=gcc-toolset-12/   # 只抓某子目录（只支持 --subdir= 形式）
```

**本地目录模式**（`verify.py` 的 `local` 子命令的包来源）——无需抓取，枚举本地 `*.rpm`（元数据在阶段 4 由验证目标上的 `rpm -qp` 读取）：

```bash
LOCAL_DIR="${OE_LOCAL_DIR:-<PACKAGE_SOURCE>}"
ls "$LOCAL_DIR"/*.rpm > "$REPORTS_DIR/local_rpm_list.txt"
```

## 2. 构建元数据目录（仓库模式）

利用本机 `rpm` 客户端对 HTTP URL 直接读取 RPM Header（无需整包下载），输出 `catalog.json`（每个 RPM 文件一条：名称/版本/架构/摘要/依赖/文件列表）：

```bash
python3 -c "import json;[print(p['file']) for p in json.load(open('$REPORTS_DIR/packages.json'))['packages']]" > /tmp/rpm_list.txt
python3 packages.py catalog /tmp/rpm_list.txt "$REPORTS_DIR/catalog.json"         # 默认 24 并行
python3 packages.py catalog /tmp/rpm_list.txt "$REPORTS_DIR/catalog.json" --workers 8
```

本机无 `rpm` 客户端时跳过本节，并在报告中注明「`catalog.json` 缺失，通用用例将退化为最小集、包间依赖检测降级」。本地目录模式无 `catalog.json` 属正常情况。

## 3. 应用跳过规则

跳过规则定义在 `scripts/test_registry.py`（`SKIP_FILENAME` / `SKIP_NAME_KEYWORDS` / `SKIP_NAME_PREFIXES`），对包清单逐个判定并分类：

- **源码包**（`.src.rpm`）：跳过验证；
- **debuginfo / debugsource 调试包**：跳过验证；
- **核心系统类库包本身**（`kernel` / `glibc` / `systemd` / `openssl-libs` / `openEuler-release` 等，按包名前缀匹配）：跳过验证，避免降级/冲突破坏系统。

跳过的包不生成 `report_*.md` / `results_*.json`，在汇总报告「跳过验证清单」中按原因列出。完整跳过清单与原因说明见 [core-lib-skip-rules.md](../references/core-lib-skip-rules.md)。

## 4. 核心类库低版本依赖提示

依据 `catalog.json` 的 `requires` 字段，按 `CORE_DEP_PATTERNS` 识别依赖核心系统类库低版本的包（如 `python(abi) = 3.9`、`GLIBCXX_3.4.29`）。这类包**仅提示不跳过**：阶段 4 编排器会输出 `[note] <包>: 依赖核心系统类库低版本 (...)，将预装目标 OS 高版本系统库后验证`，并在安装前从目标 OS 仓库预装对应系统库（`CORE_DEP_INSTALL_PKGS` 映射），再由 `dnf install` 安装验证。检测结果为空表示未命中。

本地目录模式没有 `catalog.json`，本节在阶段 4 运行时由编排器自动完成，报告中注明即可。

## 5. 形成验证计划

按包来源与用户需求确定 `verify.py` 子命令（三个子命令的连接配置完全一致，均支持 `remote` 与 `local_vm`）：

| `verify.py` 子命令 | 包来源 | 去重策略 | 报告命名 | 适用场景 |
|---|---|---|---|---|
| `all` | 源仓库下载 | 按 (name, arch) 取最新版 + 分组安装 | `report_<包名>.md` | 快速全量验证 |
| `files` | 源仓库下载 | 逐 RPM 文件独立验证 | `report_<file_stem>.md` | 全版本覆盖验证 |
| `local` | **本地 `*.rpm` 上传** | 逐 RPM 文件独立验证 | `report_<file_stem>.md` | 验证本地构建/拷贝的包，无需联网抓包 |

计划以表格记录：待测包数（按 `--range` 截取后的候选数）、跳过包数（按原因分类）、命中核心类库依赖提示的包、用户指定包、拟用 `verify.py` 子命令与 `--range`。

> **`--range N:M` 说明**：全量读取 `packages.json`，但只取按 `name` 排序后的第 N 到第 M 个软件包（1-indexed，含两端）作为候选，再经过跳过规则和依赖拓扑排序构建验证计划。最终计划中包的个数**可能超过 M-N+1**（因分组展开/依赖加入），这是正常的。`--range` 也可从 `packages.json` 的 `range` 字段自动读取（由 `packages.py fetch --range` 写入），命令行显式指定优先级更高。

## 6. 生成包计划报告

汇总第 1-5 节结果，写入 `$WORK_DIR/reports/package_plan_report.md`，结构：

```
# 包清单与验证计划报告
## 1. 包来源        （仓库 URL + 架构 / 本地目录 + rpm 数量；是否 --range）
## 2. 包清单        （总数 / 去重后待测数 / 数据文件路径 packages.json、catalog.json）
## 3. 跳过清单      （按原因：源码包 / 调试包 / 核心系统类库，列出包名）
## 4. 核心类库依赖提示 （包名 + 命中的依赖）
## 5. 验证计划      （verify.py 子命令 / 候选包数 / 指定包 / --range）+ 待确认项数量
```

阶段 4、5 需要的数据文件：`$REPORTS_DIR/packages.json`、`$REPORTS_DIR/catalog.json`（仓库模式）或 `$REPORTS_DIR/local_rpm_list.txt`（本地目录模式）。

---

## 输出要求（硬性约束）

1. **必须**将包计划报告写入 `$WORK_DIR/reports/package_plan_report.md`
2. **必须**将待确认项写入 `$WORK_DIR/reports/stage_2_pending_items.md`
3. 即使无待确认项，也必须写入文件并标注"无待确认项"（主 agent 在阶段 3 仍会追加"确认开始"总项）
4. **严禁**向用户提问（你没有向用户提问的权限，需用户决策的项一律写入待确认项文件，由主 agent 在阶段 3 统一提问）
5. **严禁**在本阶段安装任何 RPM 或修改 `scripts/test_registry.py` 中的规则（你只做清单获取、分析与报告）
6. 完成后，在你的最终回复中输出：
   - 包来源与数据文件路径（`REPORTS_DIR`、`packages.json` / `catalog.json` / `local_rpm_list.txt`）
   - 待测包数 / 跳过包数 / 命中核心类库依赖提示的包数
   - 拟用 `verify.py` 子命令
   - 待确认项数量与报告文件路径

## 待确认项格式

每条待确认项为一个 YAML 代码块，`id` 以 `pkg_` 为前缀：

```yaml
- id: pkg_<名称>            # 如 pkg_range_too_large
  category: 包清单与依赖分析
  question: "<具体问题，面向非专业用户：说明检测到什么、对验证的影响>"
  options:
    - id: <选项id>
      label: "<选项标签>"
      description: "<选择后的后果>"
  context: "<决策依据：清单数据>"
  priority: P1              # 可选，P0/P1/P2/P3
```

**待确认项场景**（每个冲突项 = 一条待确认项）：

| 检测场景 | 问题示例 |
|---|---|
| 待测包数量较多（如全量仓库上万包，耗时长且占用验证目标磁盘） | `"源仓库共有 N 个待测包，全部验证耗时长。如何处理？"` 选项：按 `--range` 分批验证（推荐） / 全量验证 / 只验证指定包 |
| 仓库同一包存在多个版本 | `"仓库中部分包有多个版本。按包名只验证最新版速度更快，逐个文件验证覆盖全但更慢。如何处理？"` 选项：按包名取最新版 `verify.py all`（推荐） / 逐 RPM 文件 `verify.py files` |
| 跳过清单命中用户点名的包 | `"您指定验证的 <包名> 属于核心系统类库/源码包/调试包，验证它可能破坏目标系统（或没有可测的功能）。如何处理？"` 选项：保持跳过（推荐） / 中止 |
| 存在依赖核心类库低版本的包 | `"有 N 个包依赖旧版本的核心系统库（如 python(abi) = 3.9，即要求 Python 3.9 的运行库）。验证时会先安装目标系统的高版本库再尝试安装，不保证成功。如何处理？"` 选项：按规则验证（推荐） / 跳过这些包 / 中止 |
| `catalog.json` 构建失败且本机无 rpm 客户端 | `"本机没有 rpm 工具，无法预先读取包的依赖和文件列表，部分包的测试用例会减少。如何处理？"` 选项：继续（推荐） / 安装 rpm 后重试 / 中止 |
| 所有包均可直接验证 | 文件标注"无待确认项" |

## 快速检查清单

阶段 2 完成后，确认以下所有项均已完成：

- [ ] `OE_WORK_DIR` / `OE_REPORTS_DIR` 已指向 `$WORK_DIR` / `$REPORTS_DIR`
- [ ] 仓库模式：`packages.json` 已生成在 `$REPORTS_DIR`；`catalog.json` 已生成（或已注明缺失原因）
- [ ] 本地目录模式：`local_rpm_list.txt` 已生成
- [ ] 跳过清单已按原因分类统计
- [ ] 核心类库低版本依赖提示已识别
- [ ] 验证计划（`verify.py` 子命令 / 候选包数 / `--range`）已确定
- [ ] 包计划报告已写入 `$WORK_DIR/reports/package_plan_report.md`
- [ ] 待确认项已写入 `$WORK_DIR/reports/stage_2_pending_items.md`（无则标注"无待确认项"）
- [ ] 未向用户提问、未安装任何 RPM

现在开始执行阶段 2 包清单获取与依赖分析。
