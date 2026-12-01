# 阶段 5：失败分析与用例补充循环

本阶段分析阶段 4 中未通过的包，区分「用例设计不足」与「真实兼容性问题」，为前者补充功能用例并重跑，直到全部处理完毕或转人工介入。

**执行方式**：作为 rpm-consistency-analysis 主 Skill 的阶段 5 子 Skill 调用，由主 agent 直接执行（不拉起子 agent）。

**前置条件**：阶段 4 已产出 `report_*.md` / `results_*.json`。

**输入参数**：

本子 Skill 接收以下三个路径/来源变量作为输入：

- `<源 RPM 仓库 URL 或本地 RPM 目录绝对路径>` -> `PACKAGE_SOURCE`
- `<工作目录绝对路径>` -> `WORK_DIR`
- `<skill目录绝对路径>` -> `SKILL_DIR`（rpm-consistency-analysis skill 目录）

- `REPORTS_DIR`：从 `migration-state.json` phase 2 的 `detail.reports_dir` 读取，缺省为 `$WORK_DIR/reports/batch_1`。

---

# 使用流程

## 1. 汇总未通过包

```bash
export OE_WORK_DIR="$WORK_DIR" OE_REPORTS_DIR="$REPORTS_DIR"
cd "$SKILL_DIR/scripts"
python3 gen_summary.py --out "$WORK_DIR/reports/report_summary.md"   # 生成 $WORK_DIR/reports/report_summary.md（含安装失败清单与根因摘要）
```

读取 `$REPORTS_DIR/results_*.json` 的 `result.overall`，按结果分类：

| `overall` | 含义 | 默认处置 |
|---|---|---|
| `install_failed` | 依赖在目标 OS 不满足 / 冲突 | 第 2 节速查 → 真实兼容性问题 |
| `test_failed` / `partial` | 已安装，功能用例失败 | 第 3 节：分析是环境因素还是用例设计问题，必要时补充用例 |
| `timeout`（用例 `timed_out=true`） | 命令卡住 | 第 3 节：给 `cmd` 加 `timeout N` 或调大用例 `timeout` |
| `no_tests` | 无可用用例 | 第 3 节：补充功能用例 |
| `disk_full` | 验证目标磁盘不足 | 阻塞性问题（第 4 节） |
| `corrupt` | RPM 完整性校验失败 | 重新下载或检查仓库源文件 |
| `download_failed` | 源仓库下载失败 | 检查验证目标网络/代理 |
| `error` / `unknown` | 执行异常 | 查看编排器日志 |

## 2. 失败原因两级查询

每次查询须在交互界面输出醒目标识（如 `【速查表命中】<包名>: <关键字>`）。

- **第 1 级**：查下表「失败原因速查表」（扁平关键字表，扫描快），命中则按「处置」列执行
- **第 2 级**：速查表未命中时，查 [package-verify-guide.md](../references/package-verify-guide.md)（测试用例命令配方、LLM 辅助设计二进制功能用例、安装与结果判定注意事项）与 [test-case-conventions.md](../references/test-case-conventions.md)（用例 schema、LLM 设计用例流程）

**失败原因速查表**：

| 关键字（`install.stderr` / 报告） | 根因 | 处置 |
|---|---|---|
| `Error:` / `conflicts` / `Nothing provides` | 依赖在目标 OS 不满足或与已装包冲突 | 真实兼容性问题：记录缺失依赖，标注为「目标 OS 依赖不满足」 |
| `python(abi) = 3.x` / `GLIBCXX_` / `libcrypto.so.1.1` 等核心类库模式 | 依赖核心类库低版本，预装高版本库后仍不满足 | 真实兼容性问题：标注为「核心系统类库版本不兼容」，不得强行降级系统库 |
| `digest` / `rpm -K --nosignature` 报错 | RPM 文件损坏/被篡改/下载截断 | 重新下载或检查仓库源文件后 `--force` 重跑 |
| `No space left` / `disk_full` | 验证目标磁盘空间不足（下载前预检 `df` vs `Content-Length` 总和） | 阻塞性问题：向用户提问是否清理（见第 4 节） |
| `Permission denied` / `Operation not permitted` | 用例需要非 root 权限，或被 SELinux 等安全机制拦截 | 对照 `package-verify-guide.md`「安装与结果判定注意事项」核对环境；属用例假设错误则改写用例，否则记为真实问题 |
| `command not found` / `No such file` | 用例假设的命令/路径在目标 OS 不存在 | 用例设计问题：按包实际文件列表（`rpm -qlp` / `catalog.json`）改写命令 |
| `timed_out=true` | 命令卡住（交互式等待或长时间运行） | 用例设计问题：`cmd` 显式加 `timeout N` 或调大用例 `timeout` |
| `key_auth=false` 认证失败 / `Permission denied (password)` | 远端 sshd 未启用密码认证 | 确认 `PasswordAuthentication yes`，或改用 `key_auth=true` |
| 远端连接超时 / `Connection refused` | 网络不通、端口/凭据错误 | 检查 `ssh` 段（或 `OE_VM_HOST/PORT/USER/PASS`）、网络/防火墙/凭据 |

## 3. 补充功能用例并重跑（循环）

```
ROUND = 1

while 存在「用例设计问题」或 no_tests 的包:

    分析 results_<包>.json 中失败用例的 stdout/stderr，确定根因
    → 真实兼容性问题：记入 failure_analysis.md，不再处理该包
    → 用例设计问题：进入下方「补充用例」

    阶段 4 功能用例设计时「保留通用用例」的包（见 reports/test_case_design.md），此时命令已安装，
      可用真实的 foo --help / foo --version 输出重新设计；仍无法安全断言则记录原因后结束该包

    按 test-case-conventions.md 设计功能用例，登记到 scripts/test_registry.py 的 SPECIFIC[<包名>]
    （cmd 通过时必须返回 exit 0；非交互、可重复、无破坏性副作用；长命令加 timeout N；
      编译类测试源码放 scripts/tests/ 并在 assets 字段列出）

    重跑该包：
      仓库模式     python3 verify.py all <包名> --force
      逐文件模式   python3 verify.py files <包名> --force
      本地目录模式 python3 verify.py local <包名> --force

    每轮后更新 migration-state.json 中 phase 5 的 detail
    （累计分析轮次、补充用例数、仍未通过的包数）

    ROUND += 1
    若 ROUND > 3 仍未通过 → 判定为真实兼容性问题，停止该包的循环
```

**硬性约束**：

- **只补充功能用例，不为让用例通过而修改验证目标系统**：不得降级核心系统类库、不得卸载已装包、不得删除目标机文件
- 手写用例只登记到 `scripts/test_registry.py` 的 `SPECIFIC` 字典（按包名 key），不修改跳过规则（`SKIP_*` / `CORE_DEP_*`）；确需调整规则时向用户提问
- 每个包默认最多补充 3 轮用例，防止为「凑通过」无限迭代
- 新增/修改用例的完整约定见 [test-case-conventions.md](../references/test-case-conventions.md)，仅在需要新增/修改用例时阅读

每轮把分析结果追加到 `$WORK_DIR/reports/failure_analysis.md`：

```
## <包名> (<overall>)
- 根因：<一句话>
- 分类：用例设计问题 / 真实兼容性问题 / 阻塞性问题
- 处理：<补充的用例 ID 与命令> / <无需处理的原因>
- 结果：<重跑后的 overall> / <未重跑>
```

## 4. 阻塞性问题（向用户提问）

遇到以下情况停止自动处理，**必须调用交互式提问工具**（见主 SKILL「调起约定与跨助手适配」）请用户选择处理方案：

| 阻塞性场景 | 提问示例 | 选项 |
|---|---|---|
| 验证目标磁盘满 | `"验证目标磁盘空间不足，继续验证会失败。是否允许清理临时目录 /tmp/oe_verify_* 与日志？"` | 允许清理临时目录（推荐） / 我已手动清理，继续 / 跳过剩余包直接出报告 |
| 验证目标失联 | `"验证目标 <host> 连接中断（网络、重启或凭据变化）。如何处理？"` | 已恢复，继续 / 跳过剩余包直接出报告 / 中止 |
| 大批包 `install_failed` 且根因相同（目标 OS 缺少依赖仓库/网络） | `"有 N 个包因 <依赖> 无法安装，根因相同：<说明>。如何处理？"` | 配置目标 OS 仓库/代理后重跑 / 记录后继续 / 中止 |
| 需要改动跳过规则或验证目标系统才能继续 | `"<包> 需要降级系统库 / 修改跳过规则才能验证，可能破坏验证目标。是否继续？"` | 不验证该包（推荐） / 确认继续 / 中止 |

用户回复记录到 `$WORK_DIR/reports/user_decisions.txt`；用户选择「中止」时把 phase 5 记为 `aborted` 并进入阶段 6。

---

## 输出要求（硬性约束）

1. **必须**生成 `$WORK_DIR/reports/report_summary.md`（`gen_summary.py --out`）
2. **必须**把每个未通过包的分析写入 `$WORK_DIR/reports/failure_analysis.md`（无未通过包时写入「所有包均已通过」）
3. **必须**在每轮分析后更新 `migration-state.json` phase 5 的 `detail`
4. **严禁**为让用例通过而修改验证目标系统或跳过规则
5. 完成后，输出：
   - 未通过包总数及分类（真实兼容性问题 / 用例补充后通过 / 阻塞性转人工）
   - 补充的用例数与重跑轮次
   - 仍未通过的包清单

## 快速检查清单

- [ ] `gen_summary.py` 已生成 `report_summary.md`
- [ ] 每个未通过包均已按两级查询分析并分类
- [ ] 需补充用例的包已登记到 `SPECIFIC` 并 `--force` 重跑
- [ ] 阻塞性问题已向用户提问并记录到 `user_decisions.txt`
- [ ] `failure_analysis.md` 已写入
- [ ] phase 5 `detail` 已更新（累计轮次 / 补充用例数 / 仍未通过数）
