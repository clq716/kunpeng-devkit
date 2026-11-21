# NEON 附属路线（AVX Plan9 → NEON Plan9，Skill 2）

## 触发条件

0. **默认双候选（isa-tier-dispatch §4）**：走 SVE 性能路线的内核默认同时生成 NEON 与 SVE 两份候选——NEON 保证仅支持 NEON 的机型（老鲲鹏 920）可用，SVE 机器上双候选同机同轮实测、per-kernel 谁快交付谁（Skill 3）。完整规则见 [isa-tier-dispatch.md](../isa-tier-dispatch.md) §4。
1. Skill 1 的 SVE 输出反复真值对齐失败，需要 NEON 版本做**数值**交叉参考
2. 业务需要交付仅支持 NEON 的老鲲鹏 920（TaiShan V110）版本

双候选默认不改变下方任何生成隔离规则；触发 1/2 是双候选之外仍有效的补充入口。

## 规则

1. 固定 128 位宽度范式，标准 tail 处理（剩余 < 1 向量时标量收尾）
2. 产物是独立交付物，**永不自动喂给 SVE 生成器**
3. 用途边界（写死）：
   - 允许：与 AVX 基准比对数值、与 SVE 候选拿数值做三方交叉比对（`--use-neon-truth` 开）
   - 禁止：作为 Skill 1 的结构参考——循环步进、分块、展开因子、谓词策略一律不得出现在 SVE 产物中
4. 正确性标准与 AVX 基准 bitwise 对齐（NEON 逐元素结构可控，可比 SVE 更严格）
5. 性能定位：在 Skill 3 择优中作为对照组参与打分（per-kernel 谁快交付谁），但这不改变其"不污染 SVE 范式"的生成隔离

## 老 920 硬件事实（参考）

老鲲鹏 920 仅 NEON（`/proc/cpuinfo` 标记：fp asimd aes pmull sha1 sha2 crc32 atomics fphp asimdhp cpuid asimdrdm jscvt fcma dcpop asimddp asimdfhm，无 sve）。如交付目标含老 920，Skill 2（NEON 路线）是唯一可用的迁移路径。
