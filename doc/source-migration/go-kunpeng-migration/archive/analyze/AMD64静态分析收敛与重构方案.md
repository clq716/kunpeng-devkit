# Go Plan 9 amd64 静态分析收敛与重构方案

> 已归档，仅供追查历史。状态和替代文档见[归档索引](../README.md)。

将内置静态分析引擎 `scripts/plan9-analysis/` 收敛为只服务「Go 侧调用栈完整且不含外部 `CALL` 的 amd64 汇编」的静态分析与优化引擎，完整保留已验证的指令、行为、模式与整核资产，并同步适配 `migration/source-migration/go-kunpeng-migration` 调用脚本与外置自测。

## 1. 目标边界与准入规则

分析入口 `scripts/plan9-analysis/plan9_analyzer.py` 与 `scripts/plan9-analysis/plan9-cfg/analyze.py` 统一通过 `--scope` 控制分析准入范围，默认取 `repo-callstack`。

| 准入模式 | 放行范围 | 典型用途 |
| --- | --- | --- |
| `repo-callstack`（默认） | 仅放行有完整 Go ABI0 声明、仓内非测试生产代码存在调用路径且不含外部 `CALL` 的函数 | 真实 Go 项目的优化分析与迁移筛选 |
| `all-go-hosts` | 在 `repo-callstack` 基础上放行无仓内生产调用方的导出 Go 声明函数 | 迁移单包独立基础库 |
| `all` | 放行全部生效的 amd64 函数（仍附带默认准入标记供对照） | 底层指令语义与局部规则单测 |

在默认模式下，每个生效的 amd64 `TEXT` 分为三类：

1. `in-scope`：同包存在唯一 Go 无体声明与完整 ABI0 帧（或经同包单指令无帧 `JMP` 转发继承声明），仓内非 `_test.go` 生产代码存在直接调用或 CPUID 函数变量分派，且可达路径不含外部 `CALL` 或隐式调用伪指令（`DUFFCOPY`、`DUFFZERO`）。唯一内置特例为仅含单处直接 `CALL runtime·memmove(SB)` 的内存搬运函数。
2. `hw-probe`：包初始化调用或 CPUID/硬件寄存器读取叶函数。仅执行轻量探测核验，不进入重数据流分析与优化缺口统计。
3. `out-of-scope`：跳过到达定义、L2/L3 匹配、行为视图与缺口计数，仅在 `briefs.json` 与索引中保留基础头信息、调用状态和明确排除原因，包括 `has-call`、`no-go-declaration`、`incomplete-go-frame`、`exported-no-repo-caller`、`no-repo-go-caller` 和 `function-value-only`。

控制流处理口径如下：

- 保留全部块内条件与无条件 `JMP`、同包单指令无帧 `JMP ·target(SB)` 尾跳转发（与 `plan9_plan.py` 对齐），以及 `external_jump_targets` 标识。
- 仅在指令级与入口准入阶段识别并拦截 `CALL`，取消所有跨过程 `CALL` 摘要推导。
- 完整保留 `architecture/`、`instructions/`、`behaviors/`、`patterns/`、`recognition/` 下已验证规则与模板；冻结 `plan9_vnni.py` 的原始字节编码解码，不再扩展长尾编码。

## 2. 第一轮：剥离外部 CALL 复杂逻辑并保留 memmove 特例

第一轮聚焦减法与下游解耦，不改变现有单函数 L0–L3 语义正确性。

1. 拆分 `plan9_calls.py` 为单函数帧/入口/纯 `JMP` 工具模块 `scripts/plan9-analysis/plan9_frame.py`：迁入帧解析、文本参数区校验、栈偏移检查、障碍判别、`abi0_move_effect` 与同包 `JMP` 转发工具；删除 `abi0_forward_effect`、`go_call_forwarding`、`private_call_scope`、`return_definitions`、`return_dependencies`、40 万步 `_closure`、`call_push_offsets`、`mark_normal_returns`、`tail_result_*` 等跨过程推导代码；更新 `plan9_api.py` 与各内部引用模块。
2. 清理跨过程分析逻辑：删除 `sdk_scalars.go` 及 `prepare.py` 的 `stdScalarCandidates` 注入；删除 `hosts.go` 与 `run.py` 中的 `call_body` 转调绑定及 `module_proof` 跨包汇编归属验证（保留 `local_layout.go` 中跨包结构体参数帧布局证明 `proof`/`complete`）；简化 `cpg.py` 与 `static_ir.py` 仅解析同包 `JMP` 转发，去除 `returns_to`、`callee_summary`、`caller_live_out` 与 `transfer_live_in`；更新 `plan9_whole.py` 的 `_terminal_move`，改为直接校验单 `CALL` 块的 `call` + `next` + `RET` 结构以保留 `runtime·memmove(SB)` 特例。
3. 清理架构冗余字段：移除 `architecture/amd64.json` 中的 `abi0_forward`、`zero_frame_nosplit`、`stdlib_scalar_returns` 及跨调用字段，保留单函数入口标志与 `implicit_call_pseudos`；移除 `plan9_asset_graph.py` 中的 `abi0_forward` 引用，保留 `recognition/regions.json` 中用于单函数局部栈槽转发的 `frame_copy_moves`。
4. 同步下游与自测：`migration/source-migration/go-kunpeng-migration/scripts/plan9_plan.py` 切换为导入 `plan9_frame`；确认 `asset_registry.py` 的 `_terminal_call_covered` 通过 `plan9_api.abi0_move_effect` 正常运行；清理 `migration/source-migration-test/plan9-analysis-selftest/` 中专门验证已删特性的废弃用例。

## 3. 第二轮：补齐仓内跨包调用栈采集与准入分流

1. 新增离线跨包 Go 调用扫描（`scripts/plan9-analysis/plan9-cfg/repo_callers.go`）：从根目录 `go.mod` 读取模块路径，计算含生效 amd64 汇编包的导入路径，利用 `go/parser` 先按 `ImportsOnly` 过滤全仓生效的非 `_test.go` 文件（跳过独立子模块、隐藏目录、`vendor`、`testdata`），仅完整解析导入目标包的文件，采集跨包直接调用（`cross-package-direct`）、跨包 CPUID 函数变量分派（`cross-package-dispatch`）、纯函数值引用（`function-value-only`）以及调用点词法守卫，哈希单独记入 `cross_package_call_sha256` 以免冲击已有 `go_host_packages` 校验。
2. 落地统一准入分类器 `classify_function_scope` 与 `--scope` 参数：在 `cpg.py`、`brief.py`、`analysis_report.py`、`analyze.py` 与 `plan9_analyzer.py` 接入 `in-scope`、`hw-probe`、`out-of-scope` 分流；`out-of-scope` 与 `hw-probe` 跳过重数据流、模式匹配与 `lifted.txt` 投影，并单列于 `index.json` 的 `out_of_scope` 与 `hw_probes` 字段。
3. 下游 9 个脚本适配：`plan9_match.py` 对齐 `in-scope` 与 `index["functions"]` 一致性校验并透传跳过行；`asset_registry.py` 与 `plan9_binding.py` 对 `out-of-scope` 和 `hw-probe` 短路；`plan9_routes.py` 渲染跨包调用来源与跳过路由；`plan9_plan.py` 将范围外条目记入跳过列表；`state_manager.py` 允许范围外函数正常登记；核对 `go-kunpeng-asset-harvester` 中的 `arch_pair_diff.py` 读取 `fingerprints.has_calls` 兼容。
4. 补全 `test_repo_callstack_scope.py` 正反例自测，覆盖同包直调、同包 CPUID 分派、跨包直调、跨包 CPUID 分派、仅 `_test.go` 调用、`has-call`、单 `runtime·memmove` 特例、`JMP` 保留、无 Go 声明与硬件探测。

## 4. 第三轮：面向优化的分析增强与对称规则去重

1. 新增单函数优化结构分析模块 `scripts/plan9-analysis/plan9_loop_opt.py`：输出 `loop_roles`（对齐前导、向量主循环、标量尾部、标量主循环）、线性访存步长 `memory_strides`、多切片/指针参数写读重叠风险 `alias_risks`、同包与跨包 Go 调用前置条件交集 `go_preconditions`，以及展开循环倍数与跨 ISA 向量原语折叠 `unroll_hints`，写入 `function.json["optimization"]` 与 `briefs.json`。
2. 升级 `lift.py` 行为视图：在 `lifted.txt` 头部展示 `preconditions` 与 `alias_risks`，在 `loop` 区块头附加循环角色、步长与展开提示，维持操作 ID 溯源和 `defects == 0`。
3. 在 `plan9_query.py` 与 `plan9_asset_graph.py` 支持规则 `"symmetric"` 字段（在编译期展开二元交换律对称匹配），将 `behaviors/` 下 8 对重复的 `*-swapped.json` 规则合并进主文件后删除副本，并同步更新 `plan9-analyzer使用与语义说明.md` 与 `doc/source-migration/go-kunpeng-migration/analyze/` 关联设计文档。

## 5. 验收与验证方式

每轮落地后执行以下独立检查并确认全部通过再提交到本地分支：

```bash
(cd migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg && GOTOOLCHAIN=local GOWORK=off GOCACHE=/tmp/p9-gocache go vet -mod=vendor ./...)
python3 -B migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9_analyzer.py version
python3 -B migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9_analyzer.py audit graph
python3 -B -m pytest -q -p no:cacheprovider migration/source-migration-test/plan9-analysis-selftest/
```

同步回归 `migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/` 下受影响的 `test_plan9_*.py` 与 `test_analysis_*.py` 用例，并确认工作区内零 `__pycache__`、`.pyc` 残留及零未授权改动。
