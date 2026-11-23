# Evidence Archive（模板验证证据存档）

> 本文件为 kernels/regions 中 `validation.evidence_id` 与映射表复核链接提供仓内存档锚点。
> 各锚点说明证据的来源、范围与适用边界；新模板命中真实项目后按三库流程回填实测证据并新增锚点。

## full-review-20261116

三库（原子/算子/算子优化）首轮全量复核：对当期全部模板执行 scoped build/link 与功能检查
（scoped 构建通过 + 功能用例通过 = `functionally-validated`；仅静态核对 = `candidate`）。
数据来源为鲲鹏 920 系列（VL=256bit）实测环境。适用边界：证明的是**模板当期版本**的编码与
功能正确性——模板正文其后任何修改都使该证据降级为历史参考，须按 `validation.status` 的
流程重新验证后引用。

## template-draft-20261121

模板起草批次一（2026-11-21）：u64-indexed-scatter 等谓词 scatter/gather 族初版落地。
状态 `candidate`——编码经三重校验（gcc 汇编 + go build + objdump 比对），功能验证待
首个命中项目回填。

## template-draft-20261123

模板起草批次二（2026-11-23）：huffman-entry-decode（12 位 peek 短表解码）、
match-copy-broadcast（dist==1 VDUP）、match-copy-chunk16 NEON 注册。
状态 `candidate`——同上，蓝本出处见各模板头注释（fastgo v7 系列，门禁通过实现）。
