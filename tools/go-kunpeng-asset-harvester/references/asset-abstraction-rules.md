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

## 5. 分层、治理与晋升协议

三库资产分两层，由算子的 `tier_role` 标明，规则见目标 Skill 的 `asset_registry.py`：

| 角色 | 条件 | 用法 |
| --- | --- | --- |
| `fast-path` | 已实现且声明了可机检 `applicability` | 匹配时判适用性，`full` 即通道 A 直出 |
| `reference-only` | 没有适用性的内核与骨架、全部手册、待回填契约 | 不判适用性，按名称词元、指令信号、魔数与领域标签召回，只作阅读材料 |

入库时 `asset_promoter.py` 核对三项证据并记入账本 `tier_evidence`：可机检适用性、`routing_test_cases` 正反样例各至少一条、第 5 道门禁的 920B 实测通过。角色仍由上述规则推出：缺任一项时把适用性草案移到不参与匹配的 `applicability_pending`，按 `reference-only` 入库，`--allow-unverified-arm64` 入库的资产因此不会直出。

治理规则：

1. 禁止为偶发长尾函数编写刚性的整核模板或整核识别规则。先用 `promotion_report.py` 看该函数族出现在多少个仓库，低于语料标定下限的交给通道 C 通用合成。
2. 禁止提交没有可用约束的 `operators/*.json`：既无 `applicability`、`match_rules` 又只有 `priority` 的是壳文件，`validate --strict` 拒绝。只记语义契约的条目明示 `family: contract-only` 与 `optimization_status: backlog`。
3. 原语的分析契约已冻结：受管原语保持证据绑定与受控注入，其余是普通积木，C 源直接 `#include` 调用。

四项晋升标准由 `promotion_report.py` 汇总证据；缺证据的只给复核建议，不改角色：

| 标准 | 证据来源 |
| --- | --- |
| 多仓真实复用频次达标 | 分析运行目录里召回或选中该资产的不同仓库数；下限取已直出内核复用数的下四分位且不低于 2 |
| 线上合成的返工率、编译失败率或性能波动偏高 | `--evidence` 提供的线上记录，缺省记为未记录 |
| 签名与副作用契约稳定，能写出不依赖函数名的适用性与正反样例 | 算子的 `applicability` 与 `semantic_contract`，路由样例取自账本 |
| 维护开销可控，且鲲鹏实测相对通用 C 合成与纯 Go 有稳定加速 | 账本的 920B 记录；与通用 C、纯 Go 的对比需人工补测 |

```bash
python3 -B scripts/promotion_report.py --target-skill <TARGET> --run <分析运行目录>... [--evidence <线上记录.json>]
```

- Good Case：`bytes-xor` 在 16 个仓库被召回。补正反路由样例、再测 920B，齐备后把草案移回 `applicability` 并改 `fast-path`。
- Bad Case：为只在 1 个仓库出现的函数写整核模板；或手改 `tier_role` 绕过实测。
