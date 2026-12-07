# arm64 / 鲲鹏性能实现规则（按需读取）

> 适用场景：编写自定义 C Intrinsics（`c2plan9`）或调优 `CODE_BLOAT` / `REG_SPILL` / 低增益热点内核时按需查阅。

### 规则 1：编译期分派 + 直接调用，禁止热路径函数变量钩子
- 使用 `//go:build` + 运行时只读 `ArchLevel`/特征布尔值直接调用目标符号；严禁在 `init()` 给包级函数变量赋值（Go 1.16~1.26 下热路径间接跳转会引入明显的小输入回归）。

### 规则 2：汇编只处理稳态主循环，Go 处理边界与指针写回
1. Go 宿主检查输入/输出安全余量、阈值并执行 `sync.Pool` / slice 指针写回（严禁在 `.s` 内写 Go 指针字段）；
2. 汇编只处理稳态主循环，遇到尾部/畸形/溢出返回整数 `errno` 由 Go 收尾或映射错误。

### 规则 3：控制 L1 I-Cache 体积、寄存器提升与禁止手改栈帧（实测数据）
- 单符号代码预算 `<= 1000 WORD`（`4 KB`）、`NOSPLIT` 栈帧 `<= 128B`：单核状态机过度展开（`always_inline` + `-O3`）会导致指令 cache 抖动和栈上频密 spill/reload，性能可能比手工精简汇编慢 `25%+`。
- ARM64 27-GPR 寄存器提升（远多于 amd64 的 15 个）：
  - 严禁把 x86 因寄存器不足而在循环内反复读写结构体字段（如表基址、重复偏移、余量计数）的内存布局照搬进 C。
  - 主循环前必须将热标量与小数组按值加载到局部变量常驻寄存器，禁止在每轮调用 `in-memory` 指针写回辅助函数，仅在退出或错误路径一次性写回。
- 单流（1X）寄存器打包写回：单流高频逐字节写出的解码循环中，先在 64-bit 寄存器内打包 4/8 字节再执行 32/64-bit 合并写入，避免逐符号 `STRB` 成为瓶颈。
- 严禁手改 `c2plan9` 栈帧头：严禁把 `c2plan9.py` 自动生成的零帧 `NOSPLIT, $0-N` 手改放大为 `$128-N`（会引入无谓的栈分裂检查和性能损耗）；调整实现时始终修改 C 源码并重新转译。
- 结构保留与热慢分离：
  - 保留源算法的状态分派（如 `twoPass` 快/慢路径切换）与有效预取，严禁为减少分支删除已证实提速的策略分支；`safe` 与 `unsafe` 等互异边界模式各自导出独立入口，不得强行合并。
  - 仅对极少命中的冷异常路径保留 `static __attribute__((noinline))`（`c2plan9.py` 默认降级为私有局部 `CALL`，合并栈深 `<= 512B`）；严禁把热循环内高频调用的匹配/拷贝助手标为 `noinline`，须消除 `HOT_LOOP_CALL` 与 `HOT_LOOP_SPILL`。
  - 默认开启 `-mtune=tsv110` 与 64B 循环对齐（`PCALIGN $64`）。
  - 超额写匹配拷贝（`kp_match_copy_wild16`）在 `offset >= 64` 时用 64B NEON 循环，精确边界走 `kp_match_copy_exact`。
  - 短匹配直走 16B 重叠写或短拷贝快路径，不加 8B 标量先导头。
- 非对称 SIMD 重构与真向量化审计：
  - `PSHUFB` 查表优先使用 ARM64 `vqtbl2q/vqtbl4q` 32B/64B 大表（或 `kp_match_expand_small_neon` 展开短周期）；`PMOVMSKB` 改为 `kp_nibble_mask_neon` 或 SVE 谓词。
  - SVE `svld1_gather` 对可变位长表编码实测慢于标量 4 符号批拼接，且 SVE 读取 16B 小表须加 `svwhilelt_b8(0, 16)` 谓词防保护页越界。
  - 量化 `u8/i8` 点积按 `<= 16KB` 分块折入 64 位，并独立探测 `ASIMDDP`。
  - GHASH 用 `vrbitq_u8` 对齐 NIST 位序；浮点归约走 `float-ulp` 差分。
- 循环携带依赖与位流打包：
  - 扫描循环内切忌让 `ctz`/`rbit+clz` 进入循环携带更新链，保持固定步长累加，仅在退出路径计算一次 `ctz`。
  - 串行解码用 `bitbuf_ops.h` 的 `kp_bitbuf_refill_tail64` 与 `kp_bitbuf_pack4_u8`/`kp_bitbuf_pack8_u8` 打包写回。
  - 多流解码维持各流独立寄存器并展开 refill；CRC32C 硬件校验优先采用 3 路交织折半掩盖延迟。
- 正例（Good）：主循环前将热字段加载到 C 局部变量并在退出时写回；保持 `HOT_LOOP_CALL = 0` 且 64B 对齐，仅冷路径保留 `noinline`；`safe`/`unsafe` 与 `twoPass` 各自独立导出。
- 反例（Bad）：把热循环内每轮调用的助手标为 `noinline`，每轮通过结构体指针读写热字段，为降体积删掉 `twoPass` 快路径或将 `safe`/`unsafe` 强行合并。

### 规则 4：独立特性按真需求选择指令集与入口粒度
- 滚动哈希/块匹配：若协议允许且源侧使用硬件指令，单独检测 `HWCAP` `CRC32`（不可挂在通用 SIMD 档下）；若约定要求逐字节一致则保留乘法哈希。
- 公共前缀扫描按指令集起步（`match_ops.h`）：`kp_match_len_neon` 从偏移 0 起步 16B NEON 循环（避免 8B 头跨缓存行致 `>= 32B` 退化），`< 16B` 短尾回落 `kp_match_len_scalar`；仅 `kp_match_len_sve` 内置 8B GPR 快头。
- 短尾叶子原语优先单调用：如校验和/短哈希同时存在块循环和短尾，优先导出完整单调用入口（如 `xxhash64-sum64`），免去小输入 Go 胶水开销。
- SVE `whilelt/whilelo + ptest` 标志语义：`Z=1` 表示全不活跃（退出用 `BEQ`），`N=1` 表示首 lane 活跃（误写 `BMI` 在 `n=0` 死循环），边界单测必测 `n=0`。
- 以实测为准：若宽 SIMD/SVE 在目标鲲鹏服务器上无收益，切换为紧凑零帧标量或单调用叶子 `c2plan9` ARM64 汇编实现（`stack_delta_max=0` + 27-GPR）继续调优，严禁放弃汇编退回纯 Go。

### 规则 5：固定种子差分与保护页要求
- 差分测试必须使用确定性种子与切片真实 `len`（禁 `[:cap]` 越界假阴性）；所有自研汇编必须通过 `PROT_NONE` 尾保护页越界读/写验证（`go_verify_gate.py render-guard`）。
