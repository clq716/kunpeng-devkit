---
status: current
covers:
  - scripts/plan9-analysis/plan9_analyzer.py
  - scripts/plan9-analysis/plan9-cfg/analysis_report.py
verified: ef740ee4
---
# plan9-analyzer 使用与语义说明

内置分析 Go 项目中调用栈完整且不含外部调用的 AMD64 Plan 9 汇编。脚本位于 `migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/`，规则资产位于同一 Skill 的 `assets/plan9-analysis/`。L0 提取指令与控制流，L1 计算寄存器、标志和内存效果，L2 识别行为，L3 识别循环、访存、区域模式与优化提示。ARM64 对端用于核对包内声明和文件选择。工具仅输出源端证据。

需要 Python 3.9+。本机首次构建提取器需要 Go 1.23+。提取器源码及依赖位于 `scripts/plan9-analysis/plan9-cfg/`，默认离线构建。省略项目根、只读取已有 CPG 时无须安装 Go。

## 准备与判定

以下命令从仓库根目录执行，先设置 `ANALYZER`，后续代码块沿用该变量。把项目路径、项目 Go 和构建 Go 换成本机路径。工作目录必须位于项目外。

```bash
ANALYZER=migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9_analyzer.py
PROJECT=/path/to/go-repo
WORK=/tmp/plan9-work
BUILD_GO="$(command -v go)"
PROJECT_GO="$BUILD_GO"
python3 -B "$ANALYZER" version
python3 -B "$ANALYZER" prepare --project-root "$PROJECT" --work-dir "$WORK" --build-go "$BUILD_GO"
python3 -B "$ANALYZER" classify --project-root "$PROJECT" --work-dir "$WORK" --build-go "$BUILD_GO"
```

`version` 返回分析规则数量、`assets_sha256`、`engine_sha256` 和运行环境。`prepare` 校验构建输入后返回提取器的 `binary` 路径。`classify` 按构建条件判定两端的生效文件，可重复传 `--file` 缩小范围。判定失败的文件列在 `reasons`，不得视为未生效。

## 分析单包或显式输入

```bash
EXTRACTOR="$WORK/build/plan9-cfg/plan9-cfg"
python3 -B "$ANALYZER" analyze --project-root "$PROJECT" --work-dir "$WORK" \
  --project-go "$PROJECT_GO" --extractor "$EXTRACTOR" --package-dir . --tag root --save-cpg
```

`--package-dir` 使用相对项目根的目录，根包为 `.`。只选该包内当前生效的 AMD64 源及 ARM64 对端。共享汇编、构建条件不明、缺少有效 AMD64 源或提取期间文件变化都会中止。不要读取失败前留下的旧索引。

显式模式可重复传 `--amd64` 和 `--arm64`，不得同时传 `--package-dir`。需要补充其他包的帧或头文件布局时，可重复传 `--layout-dir`，仅补充布局，不选择额外汇编。

```bash
python3 -B "$ANALYZER" analyze --project-root "$PROJECT" --work-dir "$WORK" \
  --project-go "$PROJECT_GO" --build-go "$BUILD_GO" --tag explicit --save-cpg \
  --amd64 pkg/func_amd64.s --arm64 pkg/func_arm64.s
```

`--extractor` 指向已准备好的程序，跳过构建。省略时用 `--build-go` 指定构建启动器，默认从 PATH 查找。项目约束版本以 `--go-version` 为准，其次按 `--project-go` 查询。两者都省略时，自动构建使用构建版本，预构建提取器则查询 Go 启动器。跨版本分析应显式指定项目版本。

`--tags`、`--amd64-level` 和 `--cgo` 必须与实际项目构建一致。`--baseline-tag` 默认 `noasmtest`，传空串关闭基线标签。`--scope` 控制函数准入范围，可选 `repo-callstack`（默认）、`all-go-hosts` 或 `all`。

自动发现汇编时，`--exclude-file <相对路径>` 跳过指定文件，可重复传。`--exclude-preflight <preflight.json>` 跳过其中登记的 Sonic Native 汇编。被跳过的文件不会打开。两者对 `classify`、`analyze` 和 `batch` 有效，不能与 `--cpg` 合用，在 `classify` 里也不能与 `--file` 合用。

## 输出与重放

默认在 `<work-dir>/analysis/<tag>/` 发布 `index.json`、`briefs.json` 和 `briefs.md`。指定 `--save-cpg` 时同时发布 `cpg.json`。使用 `--out-dir` 可直接指定输出目录。未选择包或显式文件时，按构建约束从项目发现 AMD64 源。

```bash
python3 -B "$ANALYZER" analyze --project-root "$PROJECT" --work-dir "$WORK" \
  --out-dir "$WORK/all" --save-cpg
OUT="$WORK/analysis/root"
python3 -B "$ANALYZER" analyze --cpg "$OUT/cpg.json" --summary-only
python3 -B "$ANALYZER" query --cpg "$OUT/cpg.json" --function pkg.Fn --region body --json
python3 -B "$ANALYZER" render-cfg --input "$OUT/cpg.json" --output "$WORK/cfg.md"
```

索引及快速摘要采用 `schema_version=2`。按索引中每个函数的 `directory` 读取 `function.json`、`semantics.jsonl`、`dataflow.jsonl`、`facts.jsonl`、`regions.json`、`relations.json`、`gaps.json`、`coverage.json`、`summary.json` 与 `lifted.txt`。索引另记录 `scope`、`out_of_scope`、`hw_probes` 及跨包调用哈希 `cross_package_call_sha256`；`function.json` 与 `briefs.json` 包含单函数优化证据 `optimization`。按当前索引核对摘要及 CPG 的校验值。`briefs.json` 的 `go_host` 另有 `numeric_types`（签名里各数值类型展平后的布局）和 `same_signature`（同包签名相同的 Go 函数），供试跑认定使用。

工具到此为止，不做资产匹配。绑定、候选、剩余操作和迁移路线由 Skill 的 `scripts/plan9_match.py` 读取这个目录后写到 `matching/<tag>/`。

`--summary-only` 只向标准输出写摘要，不能与 `--save-cpg` 合用。带 `--project-root` 重放时复核构建条件、源码和图中已用的内置头摘要，必要时传原提取器对应的 `--build-go`。省略项目根时仅使用图内信息。`query` 接受函数名或 ID，可重复传 `--region`。

当 `--function` 裁掉其他汇编函数时，保存的 CPG 标记 `partial_assembly_scope=true`。重放时复核图内 TEXT 和 DATA 引用，并保留可能来自图外的已知内部入口。完整图根据当前引用重新判断。

AMD64 的显式包名保留汇编拼写。例如 `example·org∕m∕p·T·Read(SB)` 的包是 `example·org∕m∕p`，成员是 `T·Read`。仓内跨包调用通过 `repo_callers.go` 离线扫描仓库里的非 `_test.go` 生产文件采集：根 `go.mod`、`go.work` 的 `use` 目录与嵌套的 `go.mod` 各按自己的模块路径解析导入，不在任何模块里的包算不出导入路径，按没有跨包调用方处理；导出的薄包装按它转发的入口记账并带 `via`。结果记录 `cross_package_calls`、`cross_package_dispatches` 与 `cross_package_call_sha256`。默认 `repo-callstack` 模式拒绝含外部 `CALL` 或 `DUFFCOPY`/`DUFFZERO` 的函数，仅保留单处直接 `CALL runtime·memmove(SB)` 后立即 `RET` 的内置特例，并放行块内及同包单指令无帧 `JMP` 转发。

Go 帧的 `name` 保留原显示名。它可能与自动分配的 `arg1`、`arg2` 等重名，这时 `fp_name` 记录汇编实际槽名。无名的两个结果分别用 `ret`、`ret1`，显式声明为 `arg1` 和 `arg2` 的结果仍用原名。跨包结构体参数帧布局仅依赖 `local_layout.go` 生成的完整帧结构证明，名称冲突或旧图无法区分占位名时保留未证结论。

指针参数只证明指针本身占用一个机器字。目标结构体或数组含未解析的内联类型时，工具保留可证的输入槽和 GC 字段前缀，标记帧不完整。遇到指针字段时只计算该字段的布局，不递归解引用。

对含 `CALL` 或隐式调用伪指令的函数，仅当可达路径只包含单处直接 `CALL runtime·memmove(SB)` 后接正常 `RET` 时予以放行；其余跨函数 `CALL` 一律拦截。放行只表示进入分析范围，调用本身仍记 `call-effects-require-summary`，函数状态为 `partial`。CPUID、XGETBV 与硬件寄存器读取叶函数及包初始化探测归入 `hw-probe`，跳过重数据流与缺口统计。依据 `architecture/amd64.json` 的 `system_registers` 与 `instructions/amd64.json` 的 `system_primitives`（端口读写、MSR、控制/调试/描述符寄存器、直接段寄存器读写、非常规 32 位 TLS 读取、无环叶函数 `PUSHFQ`/`POPFQ` 及仅含屏障与返回的裸 `LFENCE` 包装），非计算类系统原语在默认与 `all-go-hosts` 作用域归入 `out-of-scope`（原因 `x86-system-primitive`），传 `--scope all` 时仍照常展开分析供指令校验。

对同包符号槽的间接调用（如 `CALL *·fnptr(SB)`），默认准入模式按含调用排除；显式使用 `--scope all` 时仍按类型化地址与未知调用效果标记缺口。

带 `--project-root` 重放包含 `optimization` 与跨包调用证据的图时，工具同时校验 `cross_package_call_sha256`、`go_source_sha256` 和 `source_sha256`。任一摘要变化时需重新提取。

Go 会按文本顺序调整 `PUSH`、`POP` 和 `ADJSP` 后的具名槽位移。直接写物理 SP 时，汇编器不会同步修正这些位移。从改写后的第一条指令起，若路径上的 SP 位置未证，具名 SP 和 FP 访问保留 `inconsistent-stack-offset`，不据此确认参数指针或返回槽。回边重新进入改写所在块时也须复核块首。

压栈和出栈只用于计算栈深。工具不把 POP 的结果当作压入的值，也不据此确认显式 SP 访存。物理 SP 的不确定性继续传给后续读者。

具名 SP 位移加上局部帧大小和动态栈深。FP 还须计入返回地址和实际保存的 BP。调整后的位移超出有符号 32 位范围时保留同一缺口，允许截断的 `LEAL` 除外。

普通 ABI0 函数若从入口直达返回，参数指针保存到帧内对齐的 8 字节裸 SP 槽后，再从同槽整字读回，可沿原定义确认访存来源。只有 SP 定义相同、其间无覆盖、指令和编码证据一致时才能转发。物理 SP 仅支持一对等量的 64 位立即数加减，此时裸 SP 偏移须加上实际位移。未恢复、越界或绕入均保留缺口。

`plan9_frame.py` 统一校验单函数 ABI0 入口帧、栈调整与单处 `runtime·memmove(SB)` 内置搬运特例。不再跨过程展开普通被调函数的 `CALL` 副作用、返回定义或栈上参数搬运。

完整 ABI0 帧中，直接定宽 FP 访存越过声明槽边界时，`slot_overflows` 与 `gaps.json` 记录 `abi-slot-overflow`。例如单个 `uint64` 参数允许从偏移 0 读取 8 字节，从偏移 6 读取 4 字节则跨槽。读和读改写通过 `access` 区分，省略表示纯写。

完整的 ABI0 帧按最后一个参数或结果槽的末端核对 TEXT 参数区大小，不增加尾部填充。省略按零处理，带 `NOSPLIT` 时允许零或省略。大小冲突单列 `abi-argument-size-mismatch`，保留声明的槽位。旧图没有大小和省略标记时不推断。大小、标记或帧文本相互矛盾时记录 `inconsistent-text-argument-size`，须从源码重新提取。

起点在帧外或槽间填充内时，记录 `group=frame` 和字节偏移 `fp_offset`，不指定槽名或槽宽。按槽检查以实际偏移和类型布局为准，不能证明汇编中的参数名正确。取址、变址、预取和掩码读不作固定宽度的跨槽判定。

结构体参数在 `frame` 里只占一个槽，记录名字、偏移、大小和类型，不展开成员。汇编按成员访问时，按偏移核对是否落在槽内。例如 `x` 的类型含 `A [2]uint32` 和 `B uint64`，`x_A_1+4(FP)` 与 `x_B+8(FP)` 都算作对 `x` 槽的读取。成员名写错不会报告。

交换律对称的 L2 行为规则可在主 JSON 中声明 `"symmetric"`（最多 4 组 `[alias, field_a, field_b]`），由 `plan9_query.py` 在编译期展开对称变体并以规范 `id` 归因去重。

头文件先查汇编入口所在目录。内置头按 `architecture/amd64.json` 的 `assembler_headers` 从构建工具链 GOROOT 加载，路径相对 GOROOT，布尔值表示是否必需。可选头不存在时不嵌入，使用该头的文件保留诊断。`go_asm.h` 仍按包布局生成。

自动发现 AMD64 源时，若宿主位于项目内唯一可确认的嵌套标准库中，允许按同模块生效包补充 `go_asm.h` 的直接结构体字段偏移。模块根需名为 `src`、声明 `module std`，且 Go 版本与本次构建兼容。导入路径、源码集合或模块摘要发生变化时必须重新提取。显式文件、包选择与 `--layout-dir` 保持原有范围。

AMD64 的 `FMOVF` 和 `FMOVD` 从内存载入 `F0` 时，使用 x87 浮点栈。直接基址或具名 FP 槽的原文与地址字段一致时，分别记录 32 位或 64 位读取，栈顶宽度为 80 位。保守读写八个逻辑槽和浮点环境 `X87ENV`。数值转换与异常状态仍有公式缺口。反向存储、其他目的寄存器或未证明的地址继续保留未知效果。

显式长度的字符串比较先核对寄存器、立即数和 128 位访存。对 `ordered_string_indices` 中的正极性等序比较，值层记录两个长度来源、元素宽度和首尾选择，保留原始公式缺口供追溯。匹配在物理窗口边缘截断，窗口内超过有效长度则失败。沿值流核对长度、向量、基址和下标。寄存器复制保留原有的来源限制。控制字或来源无法核实、存在未排除的上游写入时不补公式。

指令表的 `raw_forms` 描述原始编码的操作数形态、适用操作和规范 VEX 前缀。`raw_encodings` 绑定实际编码。工具按首字节和长度筛选，逐项校验编码及控制流边界。使用 `audit graph` 可从 `raw-form` 追溯到指令。

原始 VMOVDQA 支持 C4/C5 形式的 X/Y 内存读取，含无变址 R12 基址和有符号 8 位位移。对齐字段记录指令要求的 16 或 32 字节边界，实际地址对齐仍需单独证明。存储、寄存器对、物理 SP 和真实变址保持未识别。

原始 `VMOVQ X0, AX` 使用 `vex-low-gpr` 的 7E 寄存器形态，源是 X 的低 64 位，目的为普通通用寄存器。只接受规范 VEX.X 和寄存器目的，拒绝 SP 目的。6E 方向由已有 `vex-low-rm` 核对。

原始 MOVL、MOVQ 寄存器传送按 89 的 reg 到 r/m 方向读取。MOVLQSX 只接受带 REX.W 的 63，读取 r/m 的低 32 位并符号扩展到 reg。这些形态允许 SP 作源，拒绝 SP 目的或多余前缀。

原始 `MOVQ` 载入支持无位移普通基址。资产声明 `sib-no-index-disp8` 后，也可读取以 `SP` 或 `R12` 为基址、无变址且可带有符号 8 位位移的地址。这一形态禁止写入 `SP`。识别编码后仍须另证槽位范围和指针来源。

字节名由 `go_low_bytes` 和 `legacy_high_bytes` 限定，寄存器归并表只用于追踪同一存储单元。扩展指令的目的必须用通用寄存器名，例如 `MOVBLZX AL, AX` 合法，`MOVBLZX AL, CL` 不合法。宽源扩展和位计数还要求寄存器源使用通用寄存器名。

整数形态启用 `sized_registers` 时，只有字节宽度的数据位置可使用字节名。移位计数按 `count_register` 独立检查，例如 `SHLW CL, BX` 可以识别，`SHLW $1, CL` 不可。该约束在构建查找表时生效。

读改写形态的目的必须是通用寄存器。启用 `explicit_byte_rex` 后，32 位目的读取 8 位源时，检查 Go 是否实际发出 REX 前缀。例如 `CRC32B SIB, AX` 读取低字节，`CRC32B SI, AX` 编码后读取了不同寄存器，后者保留缺口。

AMD64 的 `go_register_aliases` 将小写 `g` 归入 `R14`，保留源码原文。寄存器、基址和变址共用此映射。`CALL *g` 和 `JMP g` 保留间接目标，`·g(SB)` 仍是包符号。旧图若把寄存器目标解析为标签，须从源码重新提取。

包装函数取结果槽地址后尾跳到同文件私有 TEXT 时，不跨函数归因写回。包装函数按没有本地写回处理，私有正文因缺少 Go 声明列入 `out_of_scope`。

普通基址允许通用寄存器。具名 FP、SP、SB 由符号字段表示，裸 `(FP)` 和 `(SB)` 不合法。段寄存器和 TLS 作基址时不能再配普通变址。

架构资产 `segment_registers` 区分平坦段和运行时段。单段前缀可写成 `(FS)` 或 `(BX)(GS*4)`，后者访存取 GS 基址加 BX，比例不参与计算。LEA 忽略段。平坦段也不引入寄存器依赖。保留原操作数，只有地址、位移和输入均可核对时才判定同址。双段、符号混用及无法核对的比例仍保留缺口。

普通地址的索引必须使用通用寄存器并显式提供 `sib_scales` 中的整数比例。允许 `(SP)(R12*4)` 和 `(CX*1)`，拒绝 `(BX)(SP*1)`、`(BX)(CX)` 和无索引却携带有效比例的旧图。空索引和零比例同时出现等同于两者都省略。两种写法均须核对原文，不能丢掉末尾的寄存器变址组。常量位移中的乘法不计作变址。TLS 配对加载和向量索引分别核对。

高字节别名由 `legacy_high_bytes` 指定。数据寄存器、基址、变址或扩展宽度要求 REX 前缀时，高字节无法按原名编码，必须保留指令缺口。例如 `CMPB AH, BL` 可按原名分析，`CMPB AH, R8B` 不可。比较的读取范围按各自寄存器判断，写低 16 位覆盖高字节，只写低 8 位则不能证明高字节。

对启用 `imm32_below_64` 的整数搬运、比较、测试、二元算术、逻辑和有符号乘法，Go 的立即数须落在 `[-2^31, 2^32-1]`。B、W、L 操作分别取低 8、16、32 位，操作数仍保留源码原值。`CMPL AX, $-1` 与 `CMPL AX, $0xffffffff` 的标志相同。`ADDL $4294967296, AX` 越界，不能截断为零。例如 `MOVW $65536, AX` 将低 16 位置零，不能据此判定整个寄存器为零。只有所有来路都确定了写入结果槽所需的位，才报告常量。

原始字传送支持带 REX、SIB 变址和 8 位位移的 `MOVWQZX` 载入与 `MOVW` 写入。组装字节时，单个整数字面量加括号也必须与提取值相符。解码成功只恢复访存方向、宽度和地址，写入来源和下标范围仍须另证。

三操作数乘法的原始编码只识别 `IMUL3L` 的寄存器和 32 位立即数形式。按小端读取立即数，随后按源寄存器、目的寄存器的顺序还原。内存源、其他位宽、短立即数及无法核实的前缀仍保留缺口。

标量 `ROUNDSS`、`ROUNDSD` 支持寄存器源及目的，原始编码与助记符复用同一条通道规则。控制字必须在 0 到 15 之间。低两位选择舍入模式，位 2 置位时改用 MXCSR，位 3 控制精度异常抑制。保留目的高段，不对内存形式或保留位作推断。

对带 `opcodes` 的固定 VEX 访存形态，工具按前缀、操作码和 ModR/M 生成匹配模式。`raw_encodings` 只引用形态。形态声明 `sib: no-index` 时允许 R12 基址和可选有符号 8 位位移，拒绝 SP、变址和非规范 SIB。`lane_attributes.same_as` 只复用一层同元数的通道属性，位宽和通道数按当前指令单独计算。融合乘加必须区分旧目的值是乘数还是加数。

向量通道的异名关系由 `vector_lane_aliases` 提供，让资产依赖图与实际通道输出使用同一操作名。动态布局仍需逐次核对操作数、对齐与掩码条件。

显式连续写入的值未证时，按基址、变址、比例和偏移追踪被写字节。直接 `FP` 槽按偏移定位。块内按最后写入判定。跨块沿可排序的访存与地址定义链合并各路径，`may_alias` 只表示可达，仍须核对字节地址。回读含未证字节时，读操作和后续使用者保留 `depends-on-unknown-value`。所有路径完整覆盖后截断传播。

合流基址和变址的跨块复用需核对控制流和到达定义，仅限无回边的唯一直连块且无改写。单块循环只在每次迭代都向同一入口地址纯写时向外传递。其他环及其后继只在块内按地址精确匹配。掩码、多地址或其他符号访存不据此推断。

在循环、步长与优化准备阶段，`plan9_loop_opt.py` 为单函数输出 `optimization`（含 `loop_roles`、`memory_strides`、`alias_risks`、`go_preconditions` 与 `unroll_hints`），并在 `lifted.txt` 头部及各 `loop` 区块头摘要展示。调用方守卫先归一再取交集：镜像写法翻成左侧为表达式，`len`/`cap` 参与的整型比较把 `>`、`<` 化为 `>=`、`<=`，else 分支取反，顶层合取拆成单项；证明不了是整型的比较只镜像、不移位。同包薄包装（函数体只有一条把形参原样转给汇编入口的语句）对入口的调用不带守卫，入口的调用点换成薄包装调用方的调用点并带 `via`，只跨一跳；薄包装被当作函数值使用时前提记为不完整。

窄加载只定义它覆盖的位。后续写出低字节时，不依赖保留的高位。读高字节至少要求覆盖对应的 8 位。同一寄存器参与寻址时，地址仍依赖完整寄存器。无法定位写入或排序访存时，沿可能别名边保留显式未证写入，不将未决写入自动推定为该值的来源。

`memory_ordering` 描述实际执行到屏障时的访存可见性次序。已核实的指令在报告中保留 `source_gaps` 和排序依据，仍阻止跨越屏障推断内存不变。当函数无未建模访存、无调用且非暂存写到所有退出路径之间均有 `SFENCE`/`MFENCE`（路径上不穿插普通内存写），工具核销 `non-temporal-store-requires-ordering` 并记录 `non_temporal_ordering`；可能绕过屏障或路径上穿插普通写时继续保留原缺口。未知访存或指令串行化要求仍保留相应缺口。

单块处理器查询必须能复核常量选择值、同一次读取与两个无符号返回槽，才按低、高 32 位记录符号结果。未证明的运行条件仍阻止函数判为完整。孤立查询保持公式未知。

计时叶函数可将一次 `RDTSC` 或 `RDTSCP` 采样追溯到单个 64 位返回槽。`counter_outputs` 按从低到高的顺序登记 32 位分片，辅助值有独立来源。仅对直线寄存器计算记录 `runtime_read.parts`，保留 `runtime-feature-unproven`。多次采样、分支或额外访存保留原缺口。

同一函数内的多块读取须沿唯一前驱链证明运行条件。以 `XGETBV` 为例，`CPUID.1` 的 CX 第 27 位须在到达分支上为 1，选择值必须为 0。取反后同时测试多位并要求全零可以证明该位，直接测试多位只要求非零则不行。`runtime_read.guard` 保存条件来源，原始图保留公式缺口。原始编码须另验字节及其顺序后继。

零增量的栈调整不改变寄存器，但仍需确认汇编器能接受该写法。

Linux AMD64 上，Go 汇编器在普通链接和共享链接下以不同方式取得线程本地存储地址。对只有一个基本块、无内部入口的完整函数，按架构表中的 `thread_local_load` 识别连续的初始化与加载。保留临时寄存器的条件写入，不将它的旧值解释为线程地址。孤立的 TLS 变址保留未解析操作数。

按 [Go AMD64 汇编约定](https://go.dev/doc/asm#amd64)，正帧序言保存 `BP`。在普通 ABI0 入口、固定栈深且 `BP` 唯一来自入口时，直接负位移按帧大小加位移核对边界。调用之后 `SP` 与 `BP` 都按未知处理。

正常 AMD64 Go ABI0 入口的 SP 按机器字对齐。对重设 SP 后的访问，只有已证入口、帧大小和单一地址来源才可按掩码收窄偏移区间。区间内任一可能的访问越过局部帧，继续保留写入来源缺口。

定宽栈写循环若每轮先写一个元素、按元素大小递增指针并将正计数减一，工具可用常量或有上界的倍增循环证明写入范围。对符合 `recognition/regions.json` 中 `countdown_index_guards` 的单块或多块 `DECQ`/`SUBQ $1` 递减计数循环，若计数初值为不超 `0x7fffffff` 的非负常量且按比例访问当前帧内 `offset(SP)(idx*scale)`，同样记入 `stack_writes` 区间。只有整个区间落在帧内且控制流和计数定义均已核实时，才核销栈写范围。可能绕过上界、计数可能为零或无法核实回边时，保留来源缺口。

对 `BSF`/`BSR` 输入非零证明，除后置 `ZF` 分支守卫外，还支持单块前向 Known-Bits 位跟踪（常量、零扩展、`extract-mask`、`bts`、`or`/`and`/`not` 与常量逻辑移位）及同块紧随的无条件覆盖 `CMOV{L,Q}EQ`（如已知非零常量兜底）。状态写点只合流同一组完整指针参数且无未决路径时，标记 `origin.kind="multi-param"` 与 `through_params`（保留 `ambiguous=true` 标识多个候选），`store_params()` 与 `has_write_origin()` 据此核销 `unknown-write-origin` 并向别名风险与摘要透传全部写参数；混入非指针或未定来源路径时仍记未知写缺口。

入口检查覆盖所选汇编和数据引用。取用函数地址或直接引用内部偏移时，撤回依赖唯一入口的推断。单函数图重放保留已知风险。只选部分文件分析时，结论限于所选范围，不能排除外部文件中的其他引用。

## 批量分析及规则审查

```bash
python3 -B "$ANALYZER" batch --corpus-root /path/to/corpus --out-dir "$WORK/batch" --jobs 4 --audit
python3 -B "$ANALYZER" audit graph
python3 -B "$ANALYZER" audit impact --node rule:indexed-read-before-write
python3 -B "$ANALYZER" audit gaps --analysis-dir "$OUT"
```

`--corpus-root` 支持平铺项目和 `owner/repo` 目录。若根目录同时含 `index.json`、`packages.jsonl` 与 `projects/`，则按 `index.json` 的 `projects[].project_id` 选择 `projects/<owner>/<repo>/src`。重复标识、越界路径和缺失源码会终止本批。提取属性只说明入选范围，实际生效文件仍按构建条件判定。

`--project-list` 可读取每行一个项目的清单，相对路径要求同时指定 `--corpus-root`。可用 `--project` 或 `--projects` 筛选项目，重名时需指定完整项目标识。

`--jobs` 大于 1 时并发分析项目，主线程按输入顺序依次核验已完成的项目，无需等待整批结束。若 `--audit` 开始后工具或资产摘要发生变化，命令返回失败，不发布本轮汇总。

`batch` 和 `audit gaps` 归因前，按函数的 `evidence_sha256` 核对实际读取的 `semantics.jsonl`、`gaps.json`。存在传播目标时才读取并核对 `dataflow.jsonl`。所需摘要缺失或不匹配时，须重新分析后再归因。

`projects.csv` 和 `summary.json` 汇总逐项目状态、可达操作、直接缺口、传播根因及未知关系。每个可达操作只计入一个最高层级，`L1`、`L2`、`L3` 与 `unknown` 之和等于 `reachable_ops`。指定 `--audit` 时，另写规则归因报告 `audit.json`，其中独立层覆盖允许重叠。

`complete` 要求所有生效函数无缺口且无未决诊断。`skipped` 表示扫描范围无汇编候选，`no-asm` 表示未选出 AMD64 汇编，`no-active` 表示没有生效函数，三者单列。汇总键将连字符替换为下划线。默认发现跳过隐藏目录、下划线目录、`vendor` 和 `testdata`。需要检查特定文件时使用 `analyze --amd64`。

静态语料审查可对 `classify`、`analyze` 或 `batch` 传 `--include-auxiliary`，将下划线目录、`vendor` 和 `testdata` 纳入自动发现。仍忽略点目录及以点或下划线开头的文件，并核对实际构建条件。扩展范围可能包括依赖副本和测试夹具，必须与默认结果分开比较。
