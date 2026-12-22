# Go 源码迁移 Skill 演进优化步骤

对照目标流程架构与当前仓库（`tools/plan9-analyzer/` 与 `migration/source-migration/go-kunpeng-migration/`）现有实现，按 P0 至 P2 优先级分五个阶段完成演进落地，全程保持独立外部自测同步回归，确保纯鲲鹏 Linux/arm64 运行环境下的稳定性与可验证性。

## 1. 现状基线与核心差距

| 维度 | 当前仓库现状 | 目标架构要求 | 差距影响与关键文件 |
| :--- | :--- | :--- | :--- |
| 静态优化提示与常量解码 | `DATA`/`GLOBL` 常量表未进入行为视图；[plan9_loop_opt.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9_loop_opt.py) 将 `address` 误检为 `lea`，块号判序易错置前导/尾部角色；[plan9_routes.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_routes.py) 未充分消费 `optimization` | 常量表内容明文进 `lifted.txt`/`JSON`；循环角色按 CFG 可达与支配序判定；支持 `LEAQ` 步进与带变址展开提示并直接嵌入迁移简报 | `VPSHUFB` 等查表场景需人工回看 `.s` 计算字节；`LEAQ` 循环漏出 `memory_strides`（涉及 `main.go`、`cpg.py`、`lift.py`、`brief.py`、`plan9_loop_opt.py`、`plan9_routes.py`） |
| 阶段 4 输入定位与无 C 兜底 | [asset_registry.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/asset_registry.py) 将 `go-pure-fallback` 仅视为阅读与对照提示；`c2plan9-isa-synthesize` 缺少「先标量还原、再向量升级」标准两阶段流；无 `qemu-x86_64` 探测 | 有纯 Go 基线时正式以其为数学规格加静态策略简报驱动 C/ACLE 合成；无纯 Go 时走切片 `lifted.txt` 先写 `scalar.c`，经鲲鹏侧对拍后再升级 C/ACLE | 长尾无现成 C 函数仍需模型直面汇编并一次性写对向量化，定位难且返工率高（涉及 `asset_registry.py`、`plan9_plan.py`、`preflight_scan.py`） |
| 差分验证与反例收敛 | 已有 `go_verify_gate.py`、`go_dual_build_diff.py` 与 `plan9_verify_entries.py`，但缺少按 `alias_risks`/边界自动生成测试矩阵、三档纯鲲鹏预言机及最小反例 JSON 回喂循环 | 固化统一差分循环驱动，自动生成边界与重叠切片测试，三档预言机兜底，输出最小反例供模型定向修复，通过后自动多档位测速择优 | 模型首次写出的边界或别名 Bug 靠人工排查复测，周期长（涉及 `go_verify_gate.py`、`plan9_verify_entries.py`、`state_manager.py`） |
| 三库匹配与资产体系 | `atoms/primitives/` 共 219 函数仅 33 个有 `analysis_binding`（其中 20 个 `managed-region`）；`operators/` 共 272 个；`optimizations/` 含 205 整核（88 无 `applicability`）、48 骨架（26 无 `applicability`）与 63 手册 | 原子库作为模型写 C/ACLE 标准 `#include` 积木库；优化库拆为 Tier-A 高频直出核（约 30–50）与 Tier-B 参考样例库；算子库瘦身并制定晋升门槛 | 近半数整核与骨架无法自动直出却仍参与打分产生噪声，局部碎片绑定投入产出比低（涉及 `asset_registry.py`、`plan9_plan.py`、`go-kunpeng-asset-harvester`） |
| 跨包前提与大图预算 | [repo_callers.go](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/repo_callers.go) 仅认仓库根单 `go.mod`；`go_preconditions` 仅字符交集；[plan9_patterns.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9_patterns.py) 单函数共享 250000 固定预算 | 支持 `go.work`/子模块、调用点条件归一化与单跳包装传递，以及按区域优先分片预算调度 | 多模块仓漏采跨包调用、大函数触发 `budget-exhausted` 丢失核心事实（涉及 `repo_callers.go`、`hosts.go`、`plan9_patterns.py`、`amd64.json`） |

```mermaid
flowchart LR
    P0A["阶段一 P0: 静态缺陷修复与 DATA 表解码接入"] --> P0B["阶段二 P0: 纯 Go 基线升格与无 C 两阶段合成"]
    P0B --> P1A["阶段三 P1: 自动差分矩阵、反例 JSON 与鲲鹏测速循环"]
    P0B --> P1B["阶段四 P1: 三库分层瘦身、原语索引与晋升机制"]
    P1A --> P2["阶段五 P2: 多模块、前提归一化与大函数预算增强及文档同步"]
    P1B --> P2
```

## 2. 阶段一（P0，优化项 b）：补齐静态引擎直接缺口并接通下游消费

本阶段聚焦最小改动收益最高的静态精度问题，消除对 C/ACLE 合成最直接的信息盲区，暂不重构三库目录。

### 步骤 1.1：修复 `plan9_loop_opt.py` 算法与结构判定缺陷
1. 修复地址步进识别 Bug：在 [plan9_loop_opt.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9_loop_opt.py) 的 `_constant_gpr_step` 中，把 `if kind == "lea":` 改为匹配静态 IR 与 `instructions/amd64.json` 实际产出的 `"address"`，同时确认仅在无 `index`、基址等于目标寄存器且带非零整数 `offset` 时提取指针步长。
2. 修正 `_loop_roles` 控制流序：改用从函数 `entry` 出发的 CFG 广度可达距离（或支配深度）对自然循环排序，依据是否位于首个向量循环前置可达路径或后置退出路径划分 `align-prolog` 与 `scalar-tail`，消除汇编块文本排序引起的角色误判。
3. 扩展 `_unroll_hints` 与 `_memory_strides`：在 `_unroll_hints` 中除 `(base + const_off)` 连续访存外，支持带变址寄存器加固定常量偏移的展开模式（如同基址与变址寄存器、相邻成比例字节偏移序列）；在 `_memory_strides` 中允许含条件跳转的多块循环在所有写入同一迭代变量的分支步长符号一致且互不嵌套掩盖时输出步长区间或保守同向标志。

### 步骤 1.2：提取并解码 `DATA`/`GLOBL` 只读常量表进结构化视图
1. 在 [main.go](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/main.go) 与 [cpg.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/cpg.py) 中整理同包 `.s` 定义的 `DATA`/`GLOBL` 常量表条目，按总字节宽组装为紧凑十六进制字节序（设置单表大小上限，避免超大静态数组膨胀 JSON），并关联指令引用的符号偏移与读取位宽（如 128/256 位向量加载或直接查找）。
2. 在 [analysis_report.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/analysis_report.py)、[brief.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/brief.py) 与 [lift.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/lift.py) 中为函数输出结构化 `data_tables` 字段，并在 `lifted.txt` 头部及对应内存加载或字节洗牌指令旁内联展示解码后的十六进制字节串及 8/16/32/64 位整型视图。

### 步骤 1.3：接通 `plan9_routes.py` 对 `optimization` 与 `data_tables` 的消费
1. 在 [plan9_routes.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_routes.py) 读取单函数摘要的 `optimization` 与 `data_tables`，补充渲染到 `migration-briefs.md` 的策略段落中（明确列出循环角色、内存步长、重叠写参数、Go 守卫条件交集、展开倍数及只读表摘要）。
2. 把相关结构化提示接入 `determine_refactor_strategy` 与目标档位推荐逻辑，使其不仅依赖浅层指令信号，还能利用实际向量主循环步长与展开因子调整 `SVE`/`NEON` 建议。

### 阶段一验收方式与成功条件
- 执行 `GOTOOLCHAIN=local GOWORK=off go vet -C tools/plan9-analyzer/src/plan9-cfg -mod=vendor ./...` 通过，[plan9_analyzer.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/plan9_analyzer.py) `audit graph` 保持 0 errors、0 warnings。
- 在外置 `tools-test/plan9-analyzer-selftest/` 补充并全绿通过三组构造测试：`LEAQ` 步进指针提取非空 `memory_strides`；尾部前置放置于物理前段的循环仍正确判定为 `scalar-tail`；带 `DATA`/`GLOBL` 洗牌掩码表的 `.s` 样本产出准确 `data_tables` 并在 `lifted.txt` 可见。
- 回归 `migration/source-migration-test/` 下 `test_routes.py` 与受影响分析测试用例全数通过，确认下游生成的 `migration-briefs.md` 包含结构化优化线索与只读常量表摘要。

## 3. 阶段二（P0，优化项 a）：纯 Go 基线升格为一等输入与预言机，落地无基线两阶段合成

本阶段建立「通道 B（有纯 Go 基线）」与「通道 C（无纯 Go 两阶段）」的完整上下游输入契约，同时不放松对最终交付 `*_arm64.s` 的强制要求。

### 步骤 2.1：纯 Go 基线驱动的上下文包构建
1. 调整 [asset_registry.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/asset_registry.py) 的 `_select_migration_route` 与 `_select_c_seed_route`，以及 [plan9_routes.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_routes.py)：当未命中通道 A 完整标准核且 `fallback_status.verdict == "located"` 时，生成面向模型的标准化上下文包（写入 `$WORK_DIR/build/csrc/<包>/<入口>.context.json` 或等价摘要段落）。
2. 上下文包强制合并以下五类确定性材料：已定位的纯 Go 回退源码片段（标明仅作规格与测试预言机，禁止将其作为交付件）、Go 函数签名与 ABI0 帧布局、`plan9-analyzer` 输出的 `optimization` 摘要与 `data_tables`、`atoms/primitives/*.h` 中命中的相关原语函数签名单，以及按算法信号召回的 Top-K 参考内核或 `playbooks`。

### 步骤 2.2：无纯 Go / 无上游 C 场景的两阶段合成支持
1. 在 [plan9_plan.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_plan.py) 与 [state_manager.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/state_manager.py) 中为 `c2plan9-isa-synthesize` 路径增加可选中间阶段记录（如 `scalar_oracle_src` 与 `scalar_verified` 状态字段），并更新 [plan9-operator-workflow.md](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/source-migration-scan/references/plan9/plan9-operator-workflow.md) 指引：模型优先消费 `plan9_analyzer.py query --region` 的分块行为切片与 `data_tables` 撰写直白标量 `scalar.c`，经阶段三脚本核对语义等价后，再以 `scalar.c` 作为本地规格继续合成 SVE/NEON C/ACLE。

### 步骤 2.3：阶段 1 增加可选 `qemu-x86_64` 只读环境探测
1. 在 [preflight_scan.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/preflight_scan.py) 与 [tool_registry.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/tool_registry.py) 中补充只读探测 `qemu-x86_64`（记录路径、版本号及 `--cpu max` 基本可用性标记），未安装或版本过低时仅如实登记状态为 `absent` 或 `limited`，绝不阻塞后续主路径执行。

### 阶段二验收方式与成功条件
- 回归 `test_analysis_export.py`、`test_plan9_for_plan.py`、`test_routes.py` 及新增单测，验证有定位纯 Go 基线时正确生成完整上下文包且不会将纯 Go 误判为可交付结论（仍要求后续生成与验证 `*_arm64.s`）。
- 构造缺 `pure_go_fallback` 的合成用例，验证 `plan9_plan.py` 与 `state_manager.py` 正确跟踪「标量 `scalar.c` 待验证 -> 向量 C/ACLE 晋级」两步状态机，以及 `preflight_scan.py` 在无 `qemu-x86_64` 与模拟存在 `qemu-x86_64` 两种环境下的 JSON 输出格式。

## 4. 阶段三（P1，优化项 c）：固化自动化差分测试、最小反例 JSON 与鲲鹏测速循环

本阶段直接复用现有 [go_verify_gate.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/go_verify_gate.py)、[go_dual_build_diff.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/go_dual_build_diff.py) 与 [plan9_verify_entries.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_verify_entries.py)，不另起一套平行校验逻辑，将「生成差异用例 -> 双端跑数 -> 抓最小反例 -> 同入口测速择优」封装为非交互标准工具。

### 步骤 3.1：基于分析证据的差分矩阵自动生成
在 [go_verify_gate.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/go_verify_gate.py) 扩展统一差分校验子命令（或新增调用公共库模块的 `scripts/plan9_diff_loop.py` 驱动）：
1. 读取函数签名及 `function.json["optimization"]`，提取 `alias_risks` 与 `go_preconditions.guaranteed`。
2. 确定性生成测试输入矩阵：长度覆盖 `0, 1, 2, 3, 7, 8, 9, 15, 16, 17, 31, 32, 33, 63, 64, 65, 127, 128, 129, 255, 257, 4095, 4096`（尊重已证实的合法前置最小长度条件，同时单列非法长度防御测试）；非对齐起始切片（`buf[1:]` 等各模 16/64 偏移）；存在多指针写读重叠风险时自动构造前向交叉、后向交叉与同址重叠输入；针对数值/位算子补充全 0、全 `0xFF`、有符号极值、`NaN`、`Inf` 及固定随机种子向量。

### 步骤 3.2：纯鲲鹏三档预言机调度
严格围绕固定鲲鹏主机能力分层调度验证：
1. 存在纯 Go 基线：直接在鲲鹏本机通过双构建标签或同一测试进程内并行比对目标汇编入口与纯 Go 基线（位级相同或按签名规则启用 ULP 容差配置）。
2. 无纯 Go 基线且 `preflight.json` 显示 `qemu-x86_64` 可用：自动交叉编译 `CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go test -c` 生成静态测试桩，以 `GOMAXPROCS=1 GODEBUG=asyncpreemptoff=1 qemu-x86_64 -cpu max` 运行导出黄金输入输出数据文件，随后由鲲鹏原生二进制回放比对 `scalar.c` 及优化档位产物。若捕获到 `SIGILL` 等模拟指令不支持报错，立即记录诊断并无缝降级到第 3 档。
3. 无纯 Go 基线且无可用模拟器：在鲲鹏原生执行仓库自带全量 `go test` 与属性/往返不变式核对，同时在验收回执中写入 `oracle_mode: "pkg-tests-only"` 与 `review_required: true`，不得冒充完全等效证明。

### 步骤 3.3：结构化最小反例抽取与有界修复、测速串联
1. 测试失败时确定性收缩定位到最小规模出错用例，向 stdout 与报告目录写入固定格式 JSON：包含 `entry`、`oracle_mode`、`case_kind`（如 `boundary_len` / `overlap_forward` / `unaligned`）、`length`、`overlap`、`input_hex`、`expected_hex`、`actual_hex`、`first_diff_offset`、`attempt` 与上限 `max_attempts`（默认 3）。
2. 禁止无界重试：单入口超过 `max_attempts` 仍未通过时停止自动修复并输出阻断诊断，转入人工排查或改用保守标量版本。
3. 差分通过后，同一流程自动衔接 [plan9_verify_entries.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_verify_entries.py) `quick-verify` 在鲲鹏真机对已编译的 `SVE`/`NEON`/`scalar` 变体与纯 Go 基线做同入口对比测试，选出实测几何平均最优的交付物写回条目登记。

### 阶段三验收方式与成功条件
- 编写合成缺陷测试（人为在测试 C 函数里注入「len=33 尾部越界」「dst 与 src 前向 1 字节重叠处理错误」「超上限循环次数」三种错误），确认脚本自动命中并准确输出最小反例 JSON、触发 3 轮上限拦截。
- 构造缺失与伪 `SIGILL` 退出的 QEMU 模拟桩测试，确认三档预言机均不挂死、不漏报且按预期打标 `review_required: true`。

## 5. 阶段四（P1，优化项 d）：三库（原子库、算子库、算子优化库）分层瘦身与匹配重构

调整重点是从「企图自动覆盖长尾碎片」转为「高频标准核走快车道 + 长尾资产转参考与复用积木」。

### 步骤 4.1：重定位原子库 `atoms/primitives/`
1. 通过 `asset_registry.py` 自动从 9 个头文件与元数据清单提取精简机器可读目录（函数名、输入输出类型、所需特性、`replaces_x86`、典型用途与越界保证说明），供通道 B/C 上下文包按需引用。
2. 冻结为剩余 186 个未绑定原语扩写 `analysis_binding` 与向量高位活性碎片规则；清理 [plan9_plan.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_plan.py) 中对通用 C 合成路径 `#include` 已有 `primitives/*.h` 积木时的非必要片段绑定冲突与 `override` 阻塞，保留对不安全外部符号与违规内存写的约束。

### 步骤 4.2：划分优化库 `optimizations/` 为 Tier-A 与 Tier-B
1. 在 `optimizations/kernels/*/meta.json`（及对应的 `operators/*.json`）中增设清晰层级标识（如 `tier_role`: `"fast-path"` vs `"reference-only"`）：
   - Tier-A（约 30–50 个高频稳定核及高复用骨架）：必须具备完整可机检 `applicability`、独立正反验收样例与无缺陷实测记录，保留在通道 A `fast_path`。
   - Tier-B（包含现有 88 个缺 `applicability` 的整核、26 个缺 `applicability` 的骨架及全部 63 份 `playbooks`）：退出自动匹配打分与 `insufficient` 噪声报告，改为依据域标签、指令信号与魔数常量按需召回 Top-K 作为通道 B/C 编写 C/ACLE 的优质示范代码。

### 步骤 4.3：算子库 `operators/` 瘦身与晋升协议治理
1. 在 [go-kunpeng-asset-harvester](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/go-kunpeng-asset-harvester) 规范与 `asset_registry.py validate --strict` 中固化一条治理规则：不再为单个项目偶发长尾函数编写刚性 `plan9_whole.py` 模板与无可用约束的 `operators/*.json` 契约壳。
2. 明确从通道 B/C 成果晋升进 Tier-A 的四项硬条件：已在 3 个及以上独立开源仓中出现相同功能需求；Go 函数签名及访存/副作用契约稳定；能够写出不依赖函数名的 L2/L3 可机检 `applicability` 与外置正反测试样例；鲲鹏实机证明该整核相比通用 C 合成版本确有稳定加速或显著编译稳定性收益。

### 阶段四验收方式与成功条件
- 运行 `python3 -B migration/source-migration/go-kunpeng-migration/scripts/asset_registry.py validate --strict` 与 `plan9_target_graph.py` 全量通过。
- 回归 `test_analysis_acceptance.py` 与全量 `test_plan9_*.py`，确认 Tier-A 标准核保持既有 `fast_path` 命中能力，Tier-B 资产在模型上下文包中可被领域标签稳定召回且不再向迁移报告注入大量未绑定噪声。

## 6. 阶段五（P2，优化项 e）：其余增效优化项与文档收口

### 步骤 5.1：Go 前置条件归一化与多模块仓调用采集
1. 在 [plan9_loop_opt.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9_loop_opt.py) 的 `_go_preconditions` 对常见整型范围比较做语义等价归一化（如统一化简 `len(s) > N` 为 `len(s) >= N+1`），并支持从调用方跨 1 跳同包薄 Go 包装函数继承入参守卫条件。
2. 扩展 [repo_callers.go](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/repo_callers.go) 支持解析仓库根的 `go.work` 工作区与嵌套子模块 `go.mod`，补全多模块工程中跨包生产调用识别。

### 步骤 5.2：大型函数 L2/L3 查询预算分片调度
1. 调整 [plan9_patterns.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9_patterns.py) 的预算机制：把单一 250000 步全局预算拆为「按自然循环与块优先级分组的子预算配额」，防止 2,000 行以上的展开大函数因局部高频规则耗尽预算而连带丢掉主循环与出口处的关键模式事实。

### 步骤 5.3：按实测驱动增量扩展长尾 ISA 规则
1. 坚持在 `tools/plan9-analyzer/assets/plan9-analysis/instructions/amd64.json` 按实际项目遇到频度补充缺失的 EVEX 写掩码与内存广播修饰规则，禁止在 Python 分析代码中为单条助记符添加特判分支。

### 步骤 5.4：主 Skill 文档与操作手册同步并执行全量回归
1. 待步骤一至步骤五代码落地后，同步更新 [SKILL.md](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/SKILL.md)、[source-migration-scan/SKILL.md](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/source-migration-scan/SKILL.md) 与 [plan9-operator-workflow.md](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/source-migration-scan/references/plan9/plan9-operator-workflow.md)，清理已被新路由或 Tier-A/Tier-B 机制取代的冗余条款与孤儿文档，保持渐进披露与精简篇幅。
2. 同步运行 `tools-test/plan9-analyzer-selftest/` 与 `migration/source-migration-test/` 全量回归，并在真实鲲鹏环境（含多档规模样本）端到端核验阶段 1 至阶段 6 输出完整度及性能基线。

## 7. 实施排期与验收总表

| 阶段 | 优先级 | 核心产出与改动位置 | 依赖前置 | 关键验收标准 |
| :--- | :--- | :--- | :--- | :--- |
| 阶段一 | P0 | `plan9_loop_opt.py` 修复、`DATA`/`GLOBL` 解码、`plan9_routes.py` 摘要消费 | 无 | `go vet` 零告警；`audit graph` 零错误；新增 `LEAQ`/尾部/常量表自测通过 |
| 阶段二 | P0 | 纯 Go 基线上下文包、两阶段 `scalar.c` 计划流、`qemu-x86_64` 可选探测 | 阶段一 | 三通道路由在真实与构造项目准确分流；不违背 `*_arm64.s` 强制交付规则 |
| 阶段三 | P1 | 边界与重叠自动差分、三档预言机、最小反例 JSON 与真机基准串联 | 阶段二 | 注入边界/重叠/越界 bug 可在 3 轮内被反例识别或按上限中止；`SIGILL` 降级正常 |
| 阶段四 | P1 | 原语索引化、`optimizations` 分 Tier-A/Tier-B、算子库晋升规则 | 阶段一、阶段二 | `asset_registry.py validate --strict` 与 `test_analysis_acceptance.py` 全通过 |
| 阶段五 | P2 | `repo_callers.go` 多模块支持、前置条件归一化、预算分片、Skill 文档同步 | 阶段一至四 | 全量 `plan9-analyzer-selftest` 与 `migration/source-migration-test` 通过 |
