---
status: current
covers:
  - scripts/plan9-analysis/plan9_frame.py
  - scripts/plan9-analysis/plan9_loop_opt.py
  - scripts/plan9-analysis/plan9-cfg/repo_callers.go
verified: ef740ee4
---
# AMD64 调用与访问边界

阶段 4 面向「Go 侧调用栈完整且不含外部 `CALL`」的生效 amd64 函数保留单函数分析证据，不再跨过程展开普通被调函数的副作用与返回值。入口为 `scripts/plan9-analysis/plan9_frame.py`、`scripts/plan9-analysis/plan9-cfg/repo_callers.go` 与 `scripts/plan9-analysis/plan9-cfg/cpg.py`。

## 函数准入与调用边界

1. 对所有活动 amd64 `TEXT` 提取操作数与可达控制流，排除构建未生效的定义。通过 `--scope` 控制准入范围，默认 `repo-callstack`，另提供 `all-go-hosts` 与 `all`。
2. `hosts.go` 与 `repo_callers.go` 合并采集同包及跨包非 `_test.go` 生产调用路径（直接调用、CPUID 函数变量分派与调用点词法守卫），单指令无帧同包 `JMP ·target(SB)` 包装入口继承同包直连目标的 Go 声明与调用上下文。
3. 拦截可达路径上的跨函数 `CALL` 及隐式调用伪指令（`DUFFCOPY`、`DUFFZERO`），仅放行「块末尾单处直接 `CALL runtime·memmove(SB)` 后 `next` 直达纯 `RET`」的内置内存搬运特例。放行后调用本身仍带 `call-effects-require-summary` 缺口。块内条件/无条件 `JMP` 与同包尾跳转发完整保留，`external_jump_targets` 显式标记外部跳入目标。
4. `classify_function_scope` 将函数分流为 `in-scope`、`hw-probe`（包初始化或无调用无循环 CPUID/硬件寄存器读取）与 `out-of-scope`（`has-call`、`no-go-declaration`、`incomplete-go-frame`、`exported-no-repo-caller`、`no-repo-go-caller`、`function-value-only`、`x86-system-primitive`）。其中 `x86-system-primitive` 依据 `architecture/amd64.json` 的 `system_registers` 与 `instructions/amd64.json` 的 `system_primitives` 识别端口 I/O、MSR、控调/描述符寄存器、直接段寄存器操作、非标准 32 位 TLS 读（`MOVL TLS`）、无环叶 `PUSHFQ`/`POPFQ` 及仅含屏障与返回的裸 `LFENCE` 包装。`out-of-scope` 与 `hw-probe` 仅输出基础头信息与跳过原因，不进入重数据流、模式匹配及优化缺口统计（传入 `--scope all` 时仍照常展开分析供指令校验）。
5. 当存在完整非 `_test.go` 调用方集合且无 `unknown_calls`、`function_value_uses` 时，`plan9_loop_opt.py` 计算同包及跨包调用点守卫条件的交集，写入 `go_preconditions.guaranteed` 并在行为视图头部展示。
6. 无 `has-calls` 外的独立控制流分支、无局部缺口且入口 ABI0 帧完整时，栈与值流按单函数闭环核验，不再猜测跨调用保存寄存器或被调写回。

## 栈与访存

`MOVQ $8(SI), AX` 生成地址，不读取该地址的数据。`MOVQ 8(SI), AX` 返回读出的值。`MOVQ $8, AX` 装入整数。前两种的位移不能充当清零值、循环步长或算法常量。指针来源、栈范围和 GC 指针槽检查须区分取地址与解引用。

- 调用之后 SP 按未知处理。用 `--scope all` 分析含 `CALL` 的函数时，调用后的栈访问保留 `unknown-write-origin` 或 `depends-on-unknown-value`，不延用调用前的帧。
- 裸 SP 依据可追踪的压栈、出栈和入口位置求坐标。具名 SP 从局部帧上界计算偏移。对大小为 16 字节的帧，8 字节的 `slot-8(SP)` 位于偏移 8，`slot-7(SP)` 越界。缺少位宽、帧或栈深证据时不得判为局部写。
- 结果槽按字节核实写回。`_sinks` 与 `_exit_returns` 共用 `_slot_bounds` 计算起始位置、覆盖字节及越界长度。越过末端的写记入 `oversized`，越界字节不计入相邻槽。参数槽写越界或宽度未知记入 `slot_overflows`。
- 每个正常出口的每条可达路径都必须覆盖全部结果字节。多次窄写可累计，循环可能执行零次。未写全的槽列入 `missing`，对应证据见 `partial_writes`。越界按写指令记 `abi-slot-overflow`，未写全按出口记 `incomplete-exit-result`。
- 宿主帧按 ABI0 的 FP 布局给出，槽位只按偏移匹配，不看汇编里的名字。入口的 ABI 不是 ABI0 时不借用该帧：FP 相对访问按未知来源处理，`frame_complete` 为 false。宿主帧的使用方共用 `plan9_regions.applicable_frame`，包括摘要缺口与指纹。
- 栈内写按 SP 及其副本定位。通过指针参数写入且与 GC 指针槽重叠时，必须保留 `gc_pointer_writes`。ABI0 参数槽按 FP 偏移定位，汇编别名不影响核对。无名参数统一记作 `argN`。寄存器 ABI 不套用这套栈帧布局。
- `REP` 传送的 `width_bits=0` 表示总长度动态确定。`element_bits`、计数寄存器与方向标志共同描述访问。零计数、异常时部分完成和重叠访问仍需单独核对，不能自动绑定为内存复制内核。
- `SFENCE`、`MFENCE` 与 `LFENCE` 保留本地可见性屏障依据，仍阻断跨越屏障推断内存不变；浮点操作追踪 MXCSR 的控制和状态依赖，未执行数值模拟。若非暂存写在可达图上无未知访存与调用、路径上不穿插普通内存写，且所有退出路径均必经 `SFENCE`/`MFENCE`，工具将其 `non-temporal-store-requires-ordering` 移入 `source_gaps` 并记录 `non_temporal_ordering`；可能绕过屏障或路径上穿插普通写时仍保留原缺口。
- 当写点地址合流且全部可达来路均经完整帧内的已证指针参数或结构体指针字段时，记录 `origin.kind="multi-param"` 与 `through_params`（保留 `ambiguous=true` 以区分多候选），由共用接口 `store_params()` 汇总写参数与别名风险；只要混入未知来源、整型字段、偏移未证算式或帧外地址，仍保留 `unknown-write-origin`。

## 局部替换的值边界

向量位宽有两个独立约束。编码只能使用低编号寄存器时，在形态或指令族的其中一处声明 `legacy_vectors`。例如 `PSHUFL` 的 X 寄存器限 X0 至 X15，`VPSHUFD` 可以使用更高编号。编码有效后还要检查结果的有效位。

同一物理向量寄存器按架构资产中的宽度划分位段。按块反向传播到稳定，分支和回边取并集。调用边界缺少读取宽度时按整寄存器观察。其他寄存器上的宽指令不阻止当前站点绑定。

`MOVOU X4, X1` 保留高位，`VMOVDQU X4, X1` 清零高位。之后读取 Y1 时，两种情况都要核对。仅在所有路径都能证明高位不再被观察时才解除限制。每个未写满的位段必须有 `observed` 读者或明确列入 `unobserved`。间接读者缺失时禁止绑定。

乘法右移从双操作数的旧目标或三操作数的独立源取值。32 位直接乘数和掩码保留汇编立即数的原始整数表示。寄存器乘数按装载位宽取无符号值。区域和行为须引用同一表示。64 位直接乘数只接收有符号 32 位范围，避免误解隐式符号扩展。

例如 `MOVL $0x9e3779b1, AX` 再做 64 位乘法，AX 是零扩展的值。直接把相同的字面量用于 `IMULQ`，机器指令会对 32 位立即数做符号扩展，不能按前一种形式识别。

## 外置验证

在仓库根执行，另按[测试文档](AMD64静态分析工具测试.md)运行全量回归和固定语料对比。

```bash
T=migration/source-migration-test/go-kunpeng-migration-selftest
python3 -B -m pytest -q -p no:cacheprovider migration/source-migration-test/plan9-analysis-selftest/test_repo_callstack_scope.py "$T"/testcases/test_scripts/test_analysis_{address_expr,isa,repeat,avx_lanes,mxcsr,vector_assets,hash_width,contracts}.py "$T"/testcases/test_scripts/test_zcode_b3.py
```

应检查同包与跨包直调、CPUID 分派、`runtime·memmove(SB)` 内置特例、`JMP` 保留、未知目标、条件写、多个出口、循环和未知输入。语料对比须同时复核绑定、缺口、剩余操作、准入范围与可达集合。
