# 异常处理与兜底约定

> 当用户输入缺少关键信息、运行主机非鲲鹏 ARM64，或脚本/工具报错及返回空结果时按需读取。禁止在卡壳时猜测或编造结论。

## 1. 输入不完整或有歧义时的反问清单

通过助手阻塞提问工具一次问清后再继续：

| 异常情形 | 必须反问的问题 | 禁止动作 |
|---|---|---|
| 未提供 `SOURCE_ROOT` 或路径不存在 | 请提供待迁移 Go 项目的有效绝对路径。 | 禁止猜测路径或扫描无关目录 |
| 根目录无 `go.mod`/`go.work` 且含多个业务子模块 | 请确认本次迁移针对哪个子模块或全部模块。 | 禁止擅自只迁其中一个模块 |
| 运行主机为 `x86_64` 而非鲲鹏 `aarch64` | 本机无法跑 ARM64 实测与 AI Migration Tool 扫描，请确认是仅做静态适配与交叉编译，还是切换到鲲鹏主机执行。 | 禁止把交叉编译结果宣称为运行通过 |
| 私有模块拉取报鉴权失败 | 请提供该私有仓库在本地的已下载路径，用于添加 `replace`。 | 严禁搜索服务器其他目录 |

## 2. 工具失败或空返回时的降级与中止规则

| 触发条件 | 处理动作 | 恢复或出口 |
|---|---|---|
| `preflight_scan.py` 报错或返回 `no_go_sources` | 立即中止并确认是否为 Go 仓库，不进入阶段 2。 | 核实路径或改用对应语言 Skill |
| `go_verify_gate.py profile` 返回空基准或 0% 采样 | 严禁跳过汇编改造；用 `state_manager.py prioritize` 静态排序，必要时用 `render-bench` 补微基准。 | 无基准包也必须完成 `*_arm64.s` 产出与验证 |
| `scripts/plan9-analysis/plan9_analyzer.py prepare` 在弱网/离线环境失败 | 禁止静默降级；转读 [offline-dependencies.md](../environment-prepare/references/offline-dependencies.md)。 | 指向主机已有 `Go >= 1.23` 或 tarball 并传 `--build-go` |
| `c2plan9.py` 缺标准 `clang` 或 `objdump` | 使用系统标准 Clang 与 `objdump` 即可；阶段 1 的 `tool_installer.py` 已尝试自动安装，缺失时先看 `reports/tool_install_report.json` 的失败原因与登记表（[tool-registry.md](../environment-prepare/references/tool-registry.md)），仍缺则在阶段 3 确认后手动安装。 | 登记或安装 Clang 后重跑预检与 `c2plan9.py` |
| `c2plan9.py` 编译 C 报未定义外调（`memcpy`/`memset` 等）或汇编校验失败 | 检查头文件是否包含 `atoms/primitives/mem_ops.h`、`go_layout_probe.py` 结构体偏移、以及 `--go-sig` 是否精确匹配 Go 声明，禁止手改输出 `WORD` 掩盖问题。 | 修正 C 代码用 `kp_memcpy_inline` 等内联原语与签名后重编 |
| `plan9_match.py` 报源端证据缺失或过期 | 停止本包，核对源码、构建上下文、提取器与规则版本。 | 按[操作说明](../source-migration-scan/references/plan9/plan9-operator-workflow.md)重新分析和匹配，禁止复用旧结果 |
| 无现成算子匹配或迁移摘要无上游 C / 纯 Go 回退 | 不阻塞，严禁编造逻辑。结合 `migration-briefs.md`、`atoms/isa-mapping.csv` 与 `atoms/primitives/*.h` 编写 freestanding C 再送 `c2plan9.py`。 | 验证通过后可把新算子模式补录到 `operators/` |
| 阶段 4 的计划校验、受控生成、按源符号登记或差分清单报错 | 按 [plan9-failure-handling.md](../source-migration-scan/references/plan9/plan9-failure-handling.md) 逐项处理；不得跳过计划校验另写整核，不得手改生成记录。 | 修正后重跑对应命令 |
| Sonic Native `asm2arm_build.py` 缺 clang（`--go-frame`）或 SVE `--vl` | 仅 Sonic Native 专有链依赖；阶段 1 不自动安装。阶段 3 确认后执行 `asm2arm_build.py setup`，由 asm2arm_tool 仓库的 `build_tool.sh` 安装依赖与 LLVM，不得自行构建 LLVM；仍缺查登记表或改选 `skill-builtin` 路线。 | 补齐工具链或切换 `skill-builtin` 后重跑预检 |
| `plan9_verify_entries.py` 噪声大 | 用 `run --rounds-adaptive` 重测 1 次；`quick-verify` 内部固定自适应，无需该开关。 | 不得退回纯 Go |
| 目标在 `<128B` 输入上退化 `> 3%` | 按[短输入与长输入](../source-migration-scan/references/plan9/plan9-short-input.md)加长度判断，交付命令用 `--cutoff`，手工接线的登记 `state_manager.py entry --cutoff-applied`；只处理整块数据的入口用 `--long-input` 说明依据；确实无法消除时登记 `--exempt-reason "<理由>"`，gate 要求二者至少有一项。 | 不得退回纯 Go |
| `state_manager.py gate` 报 `ABBA did not beat baseline` 或 `lost ABBA decisively` | 候选慢于基线超噪声带宽；读 `plan9_verify_entries.py feedback` 调优后带 `--retune-of` 重测。 | 调优重测后仍全区间退化由 gate 降为披露；按性能理由交付纯 Go 只走[三把锁](../source-migration-scan/references/plan9/plan9-diff-oracle.md)，严禁自行回退 |
| `state_manager.py gate` 报 `missing ABI0 verification` 或缺 `final` ABBA | 检查 `arm64_file` 的 `TEXT` 符号、`//go:build` + `// +build` 标签、`reports/repo_gate_receipt.json` 与 `build/verify/abba/final/results.json`。 | 补跑 `quick-verify` 与 `repo` 后重跑 `gate` |
| `state_manager.py gate` 报 `ABBA evidence has no tier` | 手写验证清单缺少 `tier`。 | 用 `plan9_verify_entries.py scaffold` / `quick-verify` 生成并重跑 |
| 残留 `zz_go_layout_probe_test.go` | 探针进程被强杀或用了 `--keep-probe`。 | `go_layout_probe.py cleanup --project-root "$PROJECT_ROOT"` |
| 含独立 C/C++ 但未安装 `cpp-kunpeng-migration` | 阶段 1 不自动安装；记为阻塞项并停止 C/C++ 适配，见 [cpp-delegation.md](../source-migration-scan/references/cpp-delegation.md)。 | 安装同级 Skill 后从阶段 4 继续 |
| `baseline` / `go_oracle` / `go_verify_gate` 报 `network_timeout` | 核对 `go_verify_gate.py go-env`，切国内 `\|` 代理链或本地缓存重试 1 次，仍不通向用户询问代理或离线包路径。 | 恢复后重跑；不扣减候选尝试配额 |
| `migration_state.json` 的 `fixes` 里同一 `summary` 累计 3 条，或 `fixes` 总条数超过 20 | 停止自动重试，汇总报错日志与已试措施请求用户介入。 | 不得跳过失败直接导出补丁 |
