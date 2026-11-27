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

## asset-selftest-20261124

资产自测战役（z5，920B 远程真机，鲲鹏 920 7280Z / go1.26.11 / gcc10.3.1 / clang12.0.1 / VL=256bit）。
验证器为 `scripts/plan9_asset_selftest.py`，分层证据（用户确认的口径）：
**build-validated** = 真机组装/构建过；**functionally-validated** = 另过独立纯 Go oracle 差分；
**candidate** = 未验证。模板正文其后任何修改仍使证据降级为历史参考（沿用 full-review-20261116 规则）。

**可复现命令**（20261116 复核未存命令的教训——本轮起锚点必须带命令）：

```bash
# harness 在 source-migration-test/go-kunpeng-migration-selftest/（Skill 树之外，纯洁性原则），真机 = 任意
# 鲲鹏 ARM64 + Go 工具链环境（本轮实证环境：鲲鹏 920 / go1.26.11 / VL=256bit）
ST=../source-migration-test/go-kunpeng-migration-selftest
python3 -B $ST/plan9_asset_selftest.py integrity            # 镜像一致/引用存在/sha 漂移
python3 -B $ST/plan9_asset_selftest.py atoms                # CSV↔atoms.json 一致 + 逐语句组装探针（73/73）
bash    $ST/probe_templates/run_probes.sh /tmp/p            # 3 探针模板真机运行
python3 -B $ST/plan9_asset_selftest.py operators --work-dir /tmp/b2  # 29 族 schema + 19 fixtures 识别回归
python3 -B $ST/plan9_asset_selftest.py build-check --work-dir /tmp/b3 # 82 区域模板 T1（渲染+SVE 降码+组装+WORD 审计）
python3 -B $ST/plan9_asset_selftest.py kernel-build --work-dir /tmp/b4 # 36 内核 build+vet+test+oracle 差分
python3 -B $ST/plan9_asset_selftest.py recipe-check         # 12 配方 compose+冒烟 + 差分模板语法门禁
python3 -B $ST/plan9_asset_selftest.py repin                # 证据回填（本锚点）
```

结果：区域 82（14 fv 证据仍覆盖现体 / 68 build-validated）；内核 36（31 fv 含 30 个
oracle 差分 + structure-abi0-register-core 自带 ABI 测试 / 5 build-validated）；
配方 12×44 变体冒烟全绿；原子 390 行 73 语句探针全过；fixtures 19 样例识别零回归。
已知缺口（显式登记，非静默）：3 个区域模板 DIALECT GAP（向量道 FPADD/FPMUL 与
寄存器量变移 ushl 无 plan9 拼写）；emit 对资产内 SVE ld/st 标记缺 base 声明有 19 条
警告（生成时由 harness 注解，资产本体补声明留作 backlog）。


## 2026-11-27 — V2 per-host 派生 + SKILL-11/12 资产修订验证

- 范围：skill 侧 zstd-seqdecode 偏移参数化（{{BR_CURSOR_OFF}}/{{BR_BITS_READ_OFF}}）、
  plan9_host_contract.py probe 子命令、plan9_recipe_gen.py compose --binding + 残留占位符
  护栏、s2-encode NEON 清零 + pool wrapper + 差分模板、huff0-decode skeleton-4x8 +
  分派 wrapper + mirror 差分。
- 命令（skill 树）：
  - `python3 scripts/plan9_host_contract.py probe --recipe assets/.../zstd-seqdecode/recipe.json --project-root <host>`（绑定输出/缺失字段报错）
  - `python3 scripts/plan9_recipe_gen.py compose --recipe ... --binding BR_CURSOR_OFF=32 --binding BR_BITS_READ_OFF=40`
  - `python3 -B plan9_asset_selftest.py recipe-check`（12 配方 compose+asm 烟测+差分模板 gofmt 全绿）
- 命令（920B /tmp/z08perf 聚焦包）：
  - `go test ./s2 ./huff0`（s2 垃圾表差分 + huff0 镜像差分 tableLog 5/8/9/11 全过）
  - `go test -run '^$' -bench 'S2Tier|Huff0' -benchtime 2s -count 3 ./s2tier ./huff0`
- 结论：SKILL-11 档位效应实证（4KB 块 10B 档 6061 MB/s vs 错档 14B 2518 MB/s，2.4×）；
  huff0 两内核 vs 镜像全等；合成微基准 8b 持平（真树收益待集成实测，见 BACKLOG）。
- 教训：harness 桩模块的流输入 buffer 仅经裸指针被内核引用时必须包级保活——GC 看不见
  裸指针，回收后内核读复用内存产生非确定 decoded（本轮 decoded 0/576/608 漂移的根因）。
  真实宿主 ctx 内含 bitReaderShifted 值（真 slice 引用）天然安全。

## 2026-11-27 — 早期配方差分模板回补（huff-encode / lz77-parse）+ 宿主漂移登记

- 范围：huff-encode / lz77-parse 新增 differential_test.go.tmpl（oracle = 宿主
  encodeBytes / lz77() 纯 Go 函数，硬约束 11）；token-encode / flate-decode
  登记宿主漂移 host_contract（V1/V2 → V3/V4、decodeHuffmanAsmArchV1 → V3，
  实查 fastgo 现行树）——门禁将拒绝接线直至内核重 derive。
- 命令（skill 树）：`python3 -B plan9_asset_selftest.py recipe-check`
  （14 配方渲染+gofmt 全绿）
- 命令（920B fastgo 树类型检查）：渲染两个差分模板 + 内核声明 → throwaway
  放入 compress/flate/internal/deflate → `go vet .` 零输出（语法+宿主类型
  全解析；临时文件即删）。
- 登记簿变化：lz77-parse/luff 变体增 context_type/table_len 标量；4 配方
  skeleton_files["test"] 登记；token-encode/flate-decode host_contract 漂移
  声明。provenance 不涉及（配方骨架模板不在钉住范围）。
