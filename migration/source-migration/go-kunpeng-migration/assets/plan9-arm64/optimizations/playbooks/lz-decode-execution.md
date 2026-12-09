# Playbook: LZ 解码执行循环（`lz-decode-execution`）

> 适用形态：从压缩码流读取控制字或 tag 分派，执行字面量拷贝与回引匹配拷贝的解码热路径内核（如压缩流与通用多序列执行器）。仅匹配形态时读取本文。

## 1. 宿主解耦约定（避免结构体偏移漂移）

1. 优先使用扁平参数：Go 侧完成输出缓冲边界检查与上界截断，向汇编只传扁平指针、长度和纯值参数；
   所有 Go 指针字段更新留在 Go 侧（满足 GC 安全）。
2. 如需访问宿主结构体：禁止抄写硬编码偏移，先用 `scripts/go_layout_probe.py inspect --format header`
   实时生成偏移头文件。
3. 尾部保护：入口将有效上界截断到保证可写的范围；控制字游标与输出游标在块边界或错误码处
   干净写回返回，禁止在匹配中途留下未完成状态。

## 2. 鲲鹏 / ARM64 优化要点（NEON 向量化要点）

1. 匹配拷贝必须走 `atoms/primitives/match_ops.h` 的 `kp_match_copy_exact` 距离分档，
   禁止对任何距离使用逐字节循环：
   - `dist == 1`：NEON 广播（RLE）；
   - `2 <= dist < 16`：周期展开档，先从历史窗口播种，再在已写区域就地倍增至周期 `>= 8`
     （NEON 下 `>= 16`），随后按新周期用成对 8B 装载/存储（NEON 16B）推进；
   - `dist >= 16`：NEON 16B 循环 + 8B 尾；`length <= 16` 的短匹配走重叠端点快路径
     （两条定长 load/store 覆盖，无循环）。
   - 短匹配（`< 16B`）占比高时，重叠端点快路径与周期展开档是相对逐字节实现的主要增量。
2. 字面量拷贝用 `kp_copy_nonoverlap_neon`（16/64B 块），定长 16B 拷贝用 `kp_copy16_fast`；
   与匹配拷贝共用同一 NEON 档位声明。
3. 控制字处理：64 位控制字一次装载，按 tag 位序批量分派；游标寄存器常驻（27 GPR），
   把 `ctz` 等长延迟链移出循环携带链。
4. 多流与双模式执行：选用 `optimizations/skeletons/lz-seq-exec-dual/skeleton.h` 分别生成超额写档（`KP_SEQ_OVERRUN_SLACK=1`）与精确边界档（`KP_SEQ_OVERRUN_SLACK=0`），
   严禁将两种语义合并，也不得禁用宿主两遍预取；4X 多流参考 `optimizations/skeletons/bitstream-4x-decode/skeleton.h` 保持独立寄存器局部变量并逐流调用 `kp_bitbuf_refill_tail64_unchecked`。
5. 档位选择要求：拷贝主体属于拷贝/扫描类，优先采用 NEON 块拷贝档并经 `c2plan9.py` 编译生成
   （见 [plan9-operator-workflow.md](../../../../source-migration-scan/references/plan9/plan9-operator-workflow.md) 第 2 节）；如在阶段 5 ABBA 实测中发现退化再评估标量档，
   并通过 `state_manager.py entry --note` 登记实测依据。参考实现（官方 arm64 / 上游）
   为手写标量时，NEON 块拷贝档有明确提速空间，优先按算子先验直出验证。

## 3. 差分验证与基准验收要求

- 独立 Oracle：与项目纯 Go 解码实现逐字节差分；码流输入必须由基线（`-tags <neg_tag>` 纯 Go
  编码器）或冻结语料产生，禁止用被测变体自产的码流（退化码流会让解码测速虚高数倍）。
- 差分尺寸阶梯：`16B / 64B / 1KB / 64KB / 256KB` 且至少含 1 个 `>= 1MiB` 用例
  （`KP_DIFF_MANIFEST` 清单交给 `go_verify_gate.py pkg --diff-manifest` 校验）；
  全部 `< 64KB` 的语料探不到尺寸相关退化。
- 必测退化场景：`dist == 1` 极长连续、`2 <= dist < 16` 全距离逐档（配合
  `operators/match-copy-expand-small-offset.json` 契约约束）、`length < dist` 短匹配、
  紧贴输出缓冲上界与保护页尾对齐、错误码中途退出后游标状态。
- 正例（Good）：`dist` 逐档走 `kp_match_copy_exact`；差分含 `>= 1MiB` 用例；码流来自纯 Go 基线。
- 反例（Bad）：`2 <= dist < 16` 用逐字节循环；差分语料全 `< 64KB`；解码基准输入由
  迁移侧编码器自产；round-trip 通过即认定压缩输出无退化（round-trip 不检查压缩率）。
