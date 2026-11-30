# 阶段 4：RPM 安装与功能测试

本阶段先为带可执行文件的包设计功能用例，再在验证目标上安装 RPM 并逐用例执行功能测试，落盘逐包 Markdown 报告与原始 JSON。

**执行方式**：作为 rpm-consistency-analysis 主 Skill 的阶段 4 子 Skill 调用，由主 agent 直接执行（不拉起子 agent）。

**前置条件**：阶段 3 已获用户明确确认；`$WORK_DIR/reports/user_decisions.txt` 已记录用户选择；`$REPORTS_DIR` 下已有阶段 2 生成的数据文件（`packages.json` / `catalog.json` 或 `local_rpm_list.txt`）。

**输入参数**：

本子 Skill 接收以下三个路径/来源变量作为输入：

- `<源 RPM 仓库 URL 或本地 RPM 目录绝对路径>` -> `PACKAGE_SOURCE`
- `<工作目录绝对路径>` -> `WORK_DIR`
- `<skill目录绝对路径>` -> `SKILL_DIR`（rpm-consistency-analysis skill 目录）

- `SKILL_DIR`：本 skill 自知（rpm-consistency-analysis 目录 = 本子 skill 目录的上一层）。
- `REPORTS_DIR`（批次报告目录）：从 `migration-state.json` phase 2 的 `detail.reports_dir` 读取，缺省为 `$WORK_DIR/reports/batch_1`。
- 独立调用（用户直接要求跑验证、不经六阶段流程）时，`PACKAGE_SOURCE`、验证目标连接信息优先从用户提示词取，未提供则向用户提问获取。

# 使用流程

## 1. 固定报告目录并应用用户确认结果

```bash
REPORTS_DIR="${REPORTS_DIR:-$WORK_DIR/reports/batch_1}"
export OE_WORK_DIR="$WORK_DIR" OE_REPORTS_DIR="$REPORTS_DIR"
mkdir -p "$REPORTS_DIR"
cd "$SKILL_DIR/scripts"
python3 vm_config.py            # 核对生效配置（JSON，含 mode）与阶段 3 确认结果一致
```

按 `$WORK_DIR/reports/user_decisions.txt` 应用用户选择：

| 用户选择 | 操作 |
|---|---|
| 分批验证 | 确定本批次的 `--range N:M` |
| 只验证指定包 | 把包名作为编排器的位置参数 |
| 改用密码直连 | 运行编排器时加 `OE_VM_KEY_AUTH=false`（或修改 yaml `ssh.key_auth`） |
| 更换验证目标 / 源仓库 | 通过 `OE_VM_HOST/PORT/USER/PASS`、`OE_VM_MODE` 或 `source.mirror_base` 更新连接与来源后重跑 `python3 vm_config.py` 核对 |
| 跳过依赖核心类库低版本的包 | 把这些包从验证计划中排除（记录到 `user_decisions.txt`） |

连接信息也可用环境变量临时覆盖（优先级高于 yaml），例如 remote 模式密码直连：

```bash
OE_VM_KEY_AUTH=false OE_VM_HOST=10.0.0.8 OE_VM_PORT=22 OE_VM_USER=root OE_VM_PASS=xxx python3 verify.py all
```

local_vm 模式：

```bash
OE_VM_MODE=local_vm python3 verify.py all
```

## 2. 功能用例设计（必做）

> **硬性约束**：本节必须在运行任何 `verify.py` 子命令**之前**完成。验证计划内的每个包要么已有 `SPECIFIC` 功能用例，要么已明确记录「保留通用用例」的原因；否则不得进入第 3 节。

通用用例只检查「已安装、文件在、命令能找到」，不能说明功能可用。对计划内尚未登记到 `SPECIFIC` 的包，由主 agent 按本节设计功能用例（编写约定与命令配方见 [../references/test-case-conventions.md](../references/test-case-conventions.md) 与 [../references/package-verify-guide.md](../references/package-verify-guide.md) 的「LLM 辅助设计二进制功能用例」「测试用例命令配方」）。

### 2.1 确定设计范围

从 `REPORTS_DIR` 下的 `catalog.json`（本地目录模式用 `local_rpm_list.txt` 与本机 `rpm -qp` 结果）读取本批计划内每个包的 `files` / `summary` / `description` / `url`：

| 包的类型 | 处理 |
|---|---|
| `files` 含 `/usr/bin/`、`/usr/sbin/`、`/bin/`、`/sbin/` 下的可执行文件 | **必须**设计功能用例 |
| 仅含库、头文件、文档、配置等，无可执行文件 | 不设计功能用例，保留通用用例 |
| 已在 `SPECIFIC` 登记 | 不重复设计 |
| 已被跳过规则排除或被分组覆盖 | 不处理 |

全量验证（数百个包）时按批次设计：只为本批次（`--range` / 指定包）设计用例；后续批次进入阶段 4 前同样先执行本节。

### 2.2 设计步骤

1. **选目标命令**：从文件清单选出该包实际提供的可执行文件（通常取 1~3 个主要命令），结合包摘要、描述、URL 与文件清单中的 man 页确认用途和参数，不臆测接口。
2. **查只读信息**：验证目标上已装有同名命令时，可用 `foo --help` / `foo --version` / `man foo` 获取真实参数（只读，不改动系统）；包尚未安装时以上述元数据为准。
3. **构造断言**：选择非交互、可重复、无需网络或外部服务的最小输入，对命令输出或结果文件做断言，例如 `foo --version 2>&1 | grep -q 'foo'`。
4. **登记用例**：写入 `scripts/test_registry.py` 的 `SPECIFIC[<包名>]`。`tests` 第一条固定为「包已安装」（`rpm -q <包名>`），其后为功能用例；登记后编排器**只执行** `SPECIFIC` 里的用例，不再合并通用用例。
5. **无法确认安全用法时**：不登记 `SPECIFIC`，保留通用用例，并在设计清单中记录「保留通用用例」及原因；不猜测可能有破坏性的命令。

### 2.3 输出设计清单并审核

把设计结果写入 `$WORK_DIR/reports/test_case_design.md`，每个包一行：

| 包名 | 目标命令 | 用例数 | 处理 | 说明 |
|---|---|---|---|---|
| `foo` | `foo`, `foo-daemon` | 3 | 已设计 | 版本输出、帮助输出、`-t` 转换结果 |
| `foo-libs` | - | 0 | 保留通用用例 | 仅含库文件 |
| `bar` | `bar` | 0 | 保留通用用例 | 用法依赖外部服务，无法安全断言 |

审核方式按阶段 3 的用户选择（见 `$WORK_DIR/reports/user_decisions.txt`）：

- **执行前审核**（默认，沿用「人工审核后登记」）：把设计清单摘要展示给用户，用交互式提问工具阻塞等待确认（采纳全部 / 按用户意见修改后执行 / 中止），确认后才进入第 3 节。
- **直接执行**：不暂停，设计清单随报告一并交付。

---

## 3. 选择 `verify.py` 子命令并执行

按包来源选择（详见阶段 2 的对比表）：

**仓库模式——按 (name, arch) 取最新版 + 分组安装**：

```bash
python3 verify.py all                              # 验证全部待测包（已完成则跳过，断点续传）
python3 verify.py all atop inotify-tools           # 只验证指定包
python3 verify.py all --force atop                 # 强制重做指定包
python3 verify.py all --limit 5                    # 只处理前 5 个未完成包
python3 verify.py all --range 1:50                 # 截取仓库清单第 1~50 个软件包再构建计划
python3 verify.py all --range 50:100               # 截取仓库清单第 50~100 个软件包再构建计划
```

**仓库模式——逐 RPM 文件独立验证**：

```bash
python3 verify.py files                            # 每个 RPM 独立报告
python3 verify.py files --force --limit 5 --range 1:50 <包名...>   # 参数同上，另支持 --reuse-only
```

**本地目录模式**——把本机目录下的 `*.rpm` 直接上传到验证目标（VM 或远端服务器）安装测试，无需联网抓取仓库包列表。目录来源优先级：环境变量 `OE_LOCAL_DIR` > `assets/vm_config.yaml` 的 `source.local_dir`：

```bash
OE_LOCAL_DIR=/path/to/rpms python3 verify.py local      # 验证本地目录全部 RPM
python3 verify.py local atop-2.7.1-4.aarch64             # 只验证指定 file_stem/包名/文件名
python3 verify.py local --force atop                     # 强制重做指定包
python3 verify.py local --limit 5                        # 只验证前 5 个未完成包
python3 verify.py local --range 1:50                     # 截取本地清单第 1~50 个软件包再构建计划
python3 verify.py local --range 50:100                   # 截取本地清单第 50~100 个软件包再构建计划
```

> `--range N:M` 说明见阶段 2 第 5 节：全量读取 `packages.json`，只取按 `name` 排序后的第 N 到第 M 个软件包作为候选，再经过跳过规则和依赖拓扑排序构建计划，最终计划包数可能超过 M-N+1。`--new-run` 在设置了 `OE_REPORTS_DIR` 时不生效，新批次改用新的 `REPORTS_DIR`。
>
> 长时间批量验证时把编排器输出同时落盘：`python3 verify.py all 2>&1 | tee "$WORK_DIR/logs/verify_batch.log"`。

## 4. 每个目标包的验证流程

1. **上传**：编排器把 `scripts/remote_runner.py` 通过 SCP 推到验证目标的 `/tmp/oe_remote_runner.py`。
2. **获取 RPM**（两种来源，由编排器决定）：
   - **仓库模式**（`verify.py all` / `verify.py files`）：在验证目标上用 `curl` 从源仓库下载 RPM；
   - **本地目录模式**（`verify.py local`）：编排器把本地 `*.rpm` 逐个 SCP 上传到验证目标的 `/tmp/oe_verify_local/`，`remote_runner` 跳过下载直接安装本地文件。
3. **远程执行**（`remote_runner.py` 在验证目标上）：
   - （仓库模式）`curl` 下载 RPM 到临时目录；下载前预检 `df` vs `Content-Length` 总和，空间不足判为 `disk_full`；
   - `rpm -K --nosignature` 校验完整性，失败判为 `corrupt`；
   - `rpm -qpi` / `rpm -qpR` 抽取元数据（名称/版本/摘要/供应商/依赖）；
   - **源码包（.src.rpm）**：跳过验证，汇总报告列出并标注原因；
   - **普通二进制包**：`dnf install -y <本地rpm>` 安装（依赖由目标 OS 仓库解析；检测到核心类库依赖时先预装目标 OS 系统库），记录退出码/耗时/输出；
   - 依次运行每个测试用例（`sh -c '<cmd>'`，通过条件 = exit 0，支持超时）；编译类测试的源码与资产放在 `/tmp/oe_verify_assets/`；
   - 成功安装的包**保留在目标系统上不卸载**（不做 `dnf remove`），以便下游包精确版本依赖（如 yelp-devel 依赖 yelp = 2:3.34.0-1.oe1）直接满足；
   - 输出夹在 `__OE_RESULT_JSON_BEGIN__` / `__OE_RESULT_JSON_END__` 之间的 JSON。
4. **回收**：编排器解析 JSON，立即落盘 Markdown 报告与 JSON（完成一个存一个）。

## 5. 核对报告完整性

批次报告目录产物：

- `report_<包名>.md` / `report_<file_stem>.md` — Markdown 报告；
- `results_<包名>.json` / `results_<file_stem>.json` — 原始 JSON；
- `packages.json` / `catalog.json` — 包清单与元数据目录。

逐包验证完成后，比对「计划包数」与「`report_*.md` 数量」：缺少的包查看编排器日志，属于中断的用同名命令重跑（已完成的自动跳过），属于跳过规则的记入跳过清单。

## 6. 示例

**示例 1：本地 RPM 目录验证**（把本地构建/拷贝的包上传到远端服务器验证）

```bash
# 1. 配置本地 RPM 目录 (OE_LOCAL_DIR 或 assets/vm_config.yaml 的 source.local_dir)
export OE_LOCAL_DIR=/path/to/local/rpms

# 2. 配置验证目标 (远端服务器或本机 VM, 与其它子命令一致)
export OE_VM_HOST=10.0.0.8 OE_VM_PORT=22 OE_VM_USER=root OE_VM_PASS=xxx

# 3. 验证全部本地 RPM
python3 verify.py local

# 4. 汇总报告 (输出到 $WORK_DIR/reports/)
python3 gen_summary.py --out "$WORK_DIR/reports/report_summary.md"
```

**示例 2：远端服务器验证**（默认方式，从源仓库下载，用远程服务器替换默认配置）

```bash
OE_VM_HOST=10.0.0.8 OE_VM_PORT=22 OE_VM_USER=root OE_VM_PASS=xxx python3 verify.py all atop inotify-tools
# 产物：
# $REPORTS_DIR/report_atop.md        $REPORTS_DIR/report_inotify-tools.md
# $REPORTS_DIR/results_atop.json     $REPORTS_DIR/results_inotify-tools.json
```

## 7. 更新状态文件

把 `$WORK_DIR/migration-state.json` phase 4 的 `detail` 更新为：计划包数、已设计功能用例包数、保留通用用例包数、已出报告数、安装成功数、功能通过/部分通过/失败数、跳过数、`reports_dir`。

---

## 输出要求（硬性约束）

1. **必须**在运行 `verify.py` 前完成功能用例设计，并产出 `$WORK_DIR/reports/test_case_design.md`（计划内每个包都有「已设计」或「保留通用用例」的记录）
2. **必须**保证计划内的每个包要么有 `report_*.md` + `results_*.json`，要么被跳过规则排除并在汇总中列出原因
3. **必须**把 phase 4 的 `detail` 更新到 `migration-state.json`
4. 编排器运行失败（连接中断、磁盘满等阻塞性问题）时**不得**自行清理验证目标上的文件，按阶段 5 的「阻塞性问题」处理（向用户提问）
5. 完成后，输出：
   - 功能用例设计结果（已设计包数 / 保留通用用例包数）与 `test_case_design.md` 路径
   - 本批次使用的 `verify.py` 子命令与命令
   - 计划包数 / 已出报告数 / 跳过数
   - 未通过包的 `overall` 分布（`install_failed` / `test_failed` / `timeout` …），供阶段 5 使用
   - `REPORTS_DIR` 路径

## 快速检查清单

- [ ] `OE_WORK_DIR` / `OE_REPORTS_DIR` 已指向任务目录
- [ ] 生效配置（`vm_config.py`）与用户确认结果一致
- [ ] 功能用例设计已完成，`test_case_design.md` 已生成，审核方式已按用户选择执行
- [ ] `verify.py` 子命令已按包来源与用户选择执行
- [ ] 计划包数与 `report_*.md` 数量已核对
- [ ] phase 4 `detail` 已更新
- [ ] 未通过包清单已整理，交给阶段 5
