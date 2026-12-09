# ARM64 / 鲲鹏性能实现规则

> 适用场景：编写自定义 C Intrinsics（`c2plan9.py`）或调优循环栈帧、低增益热点内核。

### 规则 1：编译期分派 + 直接调用，禁止热路径函数变量钩子
- 使用 `//go:build` + 运行时只读 `ArchLevel`/特征布尔值直接调用目标符号；严禁在 `init()` 给包级函数变量赋值（热路径间接跳转会引入小输入回归）。

### 规则 2：汇编只处理稳态主循环，Go 处理边界与指针写回
1. Go 宿主检查输入/输出安全余量、阈值并执行 `sync.Pool` / slice 指针写回（严禁在 `.s` 内写 Go 指针字段）。
2. 汇编只处理稳态主循环，遇到尾部、畸形或溢出返回整数 `errno` 由 Go 收尾或映射错误。

### 规则 3：控制代码体积、寄存器常驻与结构分离

#### 代码体积与寄存器提升

单符号代码预算 `<= 1000 WORD`（`4 KB`）、`NOSPLIT` 栈帧 `<= 128B`。过度展开会引起指令 cache 抖动和栈上频密 spill/reload。

主循环前把热表基址、重复偏移和余量加载到 C 局部变量，只在退出或错误路径写回。ARM64 有 27 个可用 GPR，足够常驻这些字段；严禁把 x86 在循环内反复读写结构体字段的布局照搬进 C。

#### 栈帧与编译

默认经 `c2plan9.py` 以 `-O3` 编译，需要控栈帧或体量时传 `--opt-level auto`。严禁手改 `c2plan9.py` 生成的 `TEXT` 栈帧头、`Pcsp` 或指令编码。

#### 结构保留与热慢分离

保留源算法的状态分派（如 `twoPass` 快/慢路径）与有效预取，不合并 `safe`/`unsafe` 独立入口。

仅在极少命中的冷异常路径用 `static __attribute__((noinline))`，热循环的拷贝与匹配助手保持 `static inline`。

#### 匹配与位流写法

- 单流逐字节解码先在 64 位寄存器内打包 4/8 字节再合并写入，避免逐字节 `STRB`。
- 超额写拷贝用 `kp_match_copy_wild16`（`offset >= 64` 走 64B NEON），精确边界走 `kp_match_copy_exact`；短匹配直走 16B 重叠写或短拷贝，不加 8B 标量先导头。
- 串行解码用 `bitbuf_ops.h` 的 `kp_bitbuf_refill_tail64` 与 `kp_bitbuf_pack4_u8`/`kp_bitbuf_pack8_u8`；多流维持各流独立寄存器并展开 refill。

#### 跨架构 SIMD 要点

- `PSHUFB` 查表改用 `vqtbl2q`/`vqtbl4q` 或 `kp_match_expand_small_neon`；`PMOVMSKB` 改为 `kp_movemask_neon` 或 SVE 谓词。
- SVE 读取 16B 小表须用 `svwhilelt_b8(0, 16)` 谓词防越界。
- 量化 `u8`/`i8` 点积按 `<= 16KB` 分块并独立探测 `ASIMDDP`。
- 扫描循环内避免 `ctz`/`rbit+clz` 进入循环携带依赖链。
- CRC32C 优先 3 路交织，GHASH 用 `vrbitq_u8` 对齐位序，浮点归约按 `float-ulp` 差分。

#### 正反例

- 正例（Good）：主循环前将热字段加载到 C 局部变量并在退出时写回；保证热循环内无外部函数调用（零 `C_EXTERNAL_CALL`）且按 64B 对齐，仅冷路径保留 `noinline`；`safe`/`unsafe` 与 `twoPass` 各自独立导出。
- 反例（Bad）：把热循环内高频助手标为 `noinline`，每轮通过结构体指针读写热字段，为降体积删掉 `twoPass` 快路径或将 `safe`/`unsafe` 强行合并。

### 规则 4：独立特性按真需求选择指令集与入口粒度
- 滚动哈希/块匹配：协议允许且源侧使用硬件指令时，单独检测 `HWCAP` `CRC32`（不挂在通用 SIMD 档下）；要求逐字节一致时保留乘法哈希。
- 公共前缀扫描（`match_ops.h`）：`kp_match_len_neon` 从偏移 0 起步 16B NEON 循环（避免 8B 头跨缓存行致 `>= 32B` 退化），`< 16B` 短尾回落标量；仅 `kp_match_len_sve` 内置 8B GPR 快头。
- 短尾叶子原语优先单调用：如校验和/短哈希同时存在块循环和短尾，优先导出完整单调用入口（如 `xxhash64-sum64`），免去小输入 Go 胶水开销。
- SVE `whilelt/whilelo + ptest` 标志语义：`Z=1` 表示全不活跃（退出用 `BEQ`），`N=1` 表示首 lane 活跃（误写 `BMI` 在 `n=0` 死循环），边界单测必测 `n=0`。
- 以实测为准：若宽 SIMD/SVE 在目标机 ABBA 实测无收益，改用 `c2plan9.py` 紧凑标量 `.s`（充分利用 27-GPR）调优，严禁放弃汇编退回纯 Go。

### 规则 5：固定种子差分与保护页要求
- 差分测试使用确定性种子与切片真实 `len`（禁 `[:cap]` 越界假阴性）；所有自研汇编必须通过 `PROT_NONE` 尾保护页越界读/写验证（`go_verify_gate.py render-guard`）。
