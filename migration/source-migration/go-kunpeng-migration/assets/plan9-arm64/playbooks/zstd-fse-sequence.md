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

1. **FSE 序列解码（标量寄存器驻留为主，禁 SVE）**：
   - 三条 FSE 状态、三张表基址、位缓冲缓存（`value/bitsRead/off/base`）和 `prevOffset[3]` 全部驻留通用寄存器；
   - 严格保持目标协议的附加位逆序读取顺序（`mo → [maxBits>32 时二次 refill] → ml → ll`）与 Go 侧一致的校验顺序和错误码。
2. **序列执行拷贝（Copy Engine）**：
   - 将“字面量拷贝 + 重叠匹配拷贝”拆分为独立热循环，复用 `building-blocks/match_ops.h` 的 `kp_match_copy_exact`（NEON 16B 块拷贝 + `dist==1` 广播），对超短拷贝保持零函数调用开销。
3. **FSE 解码表构建（`buildDtable`）**：
   - 以标量紧凑循环配合直接寻址为主；仅在端到端 profile 确认占比 ≥ 5% 时才单独汇编化，否则保持纯 Go。

## 3. 差分验证与影子对拍

* **随机合法上下文差分**：覆盖 `ll == 0` 且 `offsetValue <= 2` 的重复偏移边界、全部错误出口（零偏移匹配 / `ml` 越界 / 字面量不足 / 块超限 / 读穿）、以及真实压缩流逐字节比对。
* **Shadow 克隆对拍模式（调试利器）**：若端到端出现难以定位的偶发差异，在测试开关下克隆输入上下文同步跑 Go 参考实现，首次分歧即 panic 定位具体序列号。
