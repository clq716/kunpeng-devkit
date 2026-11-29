# Playbook: Zstd FSE 多状态序列解码与执行（`zstd-fse-sequence`）

> 适用形态：Zstd / FSE（有限状态熵）多状态机同步解码（`ll/ml/of` 三状态更新 + 逆序附加位读取 + `prevOffset[3]` 重复偏移树）以及序列执行拷贝循环。

## 1. 宿主解耦（防结构漂移）

* Zstd 生态不同版本/分支的 `bitReader`（3 字段 vs 4 字段 `cursor`）、`seqDecs`、`decSymbol` 字段偏移极易变动。
* **强制前置步骤**：写第一行代码前，先运行：
  ```bash
  python3 -B "$SKILL_DIR/scripts/go_layout_probe.py" inspect \
    --project-root "$PROJECT_ROOT" --pkg <zstd_pkg> \
    --types bitReader,sequenceDecs --format header --out layout.h
  ```
* 推荐采用 **Flat ABI 私有上下文**：在 Go 侧组装一个仅由迁移代码拥有的紧凑 `seqDecodeCtx`（全值/基础指针，零宿主结构体内部偏移依赖）传给内核，使内核彻底免疫上游结构体调整。

## 2. 鲲鹏 / ARM64 优化要点

1. **FSE 序列解码与 27-GPR 寄存器提升（标量常驻，禁 SVE）**：
   - **充分利用 ARM64 27 GPR**：解码与融合执行循环（含同步执行路径）前必须将三张表基址、`prevOffset[0..2]` 与 `litRemain` 按值提升至 C 局部变量（退出/错误时写回），**严禁照搬 amd64 15-GPR 每轮调用 `in-memory` 指针写回辅助函数或每迭代回写内存字段**；当 `maxBits <= 56` 时每轮只做 1 次 `kp_bitbuf_refill_tail64` 与 1 次越界检查，控制 `NOSPLIT` 栈帧 `<= 128B`（`<= 1000 WORD`）。
   - 严格保持目标协议的附加位逆序读取顺序与 Go 侧一致的校验顺序和错误码。
2. **序列执行拷贝（热慢严格分离）**：
   - `ll<=16 && ml<=16` 短拷贝快路径用 `match_ops.h` 的 `kp_copy16_fast`；变长/重叠慢拷贝保持常规 `static inline`（**严禁加 `always_inline`**）；`safe` 与主变体在 Go 侧共享同一 `.s` 入口（不重复编机器码），必要时用 `c2plan9 --opt-level auto`。
3. **FSE 解码表构建（`buildDtable`）**：
   - 以标量紧凑循环配合直接寻址为主；仅在端到端 profile 确认占比显著且 ABBA 净胜后保留，否则回滚纯 Go。

## 3. 差分验证与影子对拍

* **随机合法上下文差分**：覆盖 `ll == 0` 且 `offsetValue <= 2` 的重复偏移边界、全部错误出口（零偏移匹配 / `ml` 越界 / 字面量不足 / 块超限 / 读穿）、以及真实压缩流逐字节比对。
* **Shadow 克隆对拍模式（调试利器）**：若端到端出现难以定位的偶发差异，在测试开关下克隆输入上下文同步跑 Go 参考实现，首次分歧即 panic 定位具体序列号。
