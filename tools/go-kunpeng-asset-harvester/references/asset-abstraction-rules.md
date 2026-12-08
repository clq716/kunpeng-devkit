# 通用化抽象、脱敏规范与 10% 差异四分流

合入 `go-kunpeng-migration/assets/plan9-arm64/` 的每个文件都必须脱离具体开源项目，保持 freestanding 可编译且可跨项目复用。

## 1. 同族 10% 差异四分流决策表

当多个项目实现同一算法家族且存在局部差异时，按 `arch_pair_diff.py` 输出的 `variant_triage` 分流：

| 差异类型 | 判定特征 | 沉淀策略 | 禁止行为 |
| --- | --- | --- | --- |
| `param_only` | 仅哈希位数、阈值、乘数、最小匹配长度等常量不同 | 合并为 1 个参数化 kernel 或 skeleton，将常量提升为参数或宏 | 禁止按项目复制出多个几乎相同的 kernel |
| `outer_codec_or_struct` | 90% 内层热操作相同，10% 差在输出 token 编码或结构体布局 | 共性热操作入 `atoms/primitives/` 与子 kernel，外层循环入 `skeleton.h` | 禁止把私有结构体偏移写死在通用 kernel 中 |
| `distinct_wire_format` | 输入输出字节流协议严格互斥（如 Snappy 块与 LZ4 块） | 建 2 个独立 kernel，经 `uses_atoms` 共享底层原语，写互斥 `match_rules` | 禁止用宽泛关键字导致两个算子互相抢占 |
| `perf_tier_upgrade` | 位级语义完全一致，但新仓 ARM64 优化手法更快 | 不新建 operator，作为既有算子新 `tier` 或升级候选送 920B 新旧 ABBA 裁决 | 禁止未经 ABBA 对比直接覆盖既有高速档位 |

## 2. 四层资产归属标准

- 指令映射（`atoms/isa-mapping.csv`）：单条指令或 2–3 条固定等价序列。
- 内联原语（`atoms/primitives/<domain>_ops.{h,json}`）：5–30 行无状态 `static inline` 函数，可被多个 kernel 或 skeleton 复用。
- 独立 kernel（`operators/<id>.json` + `optimizations/kernels/<id>/`）：签名仅含基础整数、切片或原始指针，无 GC 指针写屏障，独立编译且可跑完整差分验证。
- 骨架与范式（`optimizations/skeletons/`、`optimizations/playbooks/`）：循环依赖调用方自定义结构体、复杂状态机或需要跨函数重构的通用优化策略。

## 3. 脱敏与纯洁性红线

1. 命名规范：算子 ID 使用 `领域-算法-关键特征` 小写连字符格式（如 `bytes-search-pair`、`gf256-mul-xor`），禁止出现开源仓名、组织名或作者 ID。
2. 头文件限制：kernel 与 primitive 仅允许 `<stdint.h>`、`<stddef.h>`、`<stdbool.h>`、`<arm_neon.h>`、`<arm_sve.h>`、`<arm_acle.h>` 及 `atoms/primitives/*.h`，禁止 `<stdio.h>`、`<stdlib.h>`、`<string.h>`。
3. 宏隔离要求：`skeleton.h` 与 `primitives/*.h` 内的 SVE、CRC、DotProd、Crypto 代码块必须加 `#ifdef __ARM_FEATURE_*` 保护，确保在纯 `armv8-a` 与完整 920B ISA 双档下均能 0 报错编译。
4. 溯源分离：项目名称、commit SHA 与采集批次仅写入 `staging/<id>/manifest.json` 和 `doc/source-migration/go-kunpeng-migration/` 溯源账本，绝不写入 `payload/`；同时禁止在 `payload/` 内残留 `commit <hash>`、`PR #N` 及 `Signed-off-by:` 等 Git 元数据。

## 4. 正反例对照

- Good Case：签名 `func FindPair(src []byte, a, b byte) int`，`payload/optimizations/kernels/byte-find-any2/neon.c` 仅引入 `<stdint.h>` 和 `<arm_neon.h>`，不包含任何项目名注释。
- Bad Case：签名 `func FooCompress(enc *ProjEncoder, dst []byte)`，C 文件注释写入具体仓库 URL 或 `offsetof(ProjEncoder, table) == 48`。
