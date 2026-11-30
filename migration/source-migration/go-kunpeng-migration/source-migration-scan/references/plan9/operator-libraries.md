# Plan 9 资产目录（v7）

`assets/plan9-arm64/` 按跨项目通用性与宿主耦合度分为 6 个独立目录，用于自定义内核转译与多档向量加速：

| 目录 | 定位 | 形态 | 典型用途 |
| :--- | :--- | :--- | :--- |
| `standard-kernels/` | 零宿主耦合通用纯函数原语 | `scalar.c` / `neon.c` / `sve.c` + `index.json` | 语义或魔数命中后经 `c2plan9.py` 直接生成多档 `.s`（如 `u64-sum`、`bytes-xor`、`bounded-first-difference`、`crc32c`、`xxhash64`、`utf8-ascii-valid`） |
| `building-blocks/` | 可组合高频微构件 | C `static inline` 头文件（`bitbuf_ops.h`、`match_ops.h`、`hash_ops.h`）与系统指令模板（`flush-icache.s.tmpl`） | 供 Playbook 或自定义内核通过 `-I building-blocks` 直接 `#include` |
| `playbooks/` | 复杂状态机优化参考 | 项目无关 Markdown + `index.json`（含解耦约定、鲲鹏注意事项、差分模式） | 指导 Agent 结合目标项目纯 Go 源码与 `go_layout_probe.py` 偏移现场合成（如 `lz77-hash-matcher`、`huffman-bitstream-decode`、`bitstream-token-encode`、`multi-state-entropy-sequence`） |
| `contracts/` | 算子语义约定库 | `contracts.json`（40 项纯语义约定） | 明确别名、边界、溢出、舍入与重哈希等价条件，驱动测试选例 |
| `abi-examples/` | Go Plan 9 ABI0 样板 | 6 个 `structure-*` 样板目录 | 指导 `<50` 行极短标量/系统指令汇编手写 |
| `tests/` | 通用测试模板与用例 | `cases.json`（28 族 146 边界）+ `writable_calls/states` + `guard_page_test.go.tmpl` + `benchmark_test.go.tmpl` | 为候选实现提供独立 Oracle 差分、内存隔离检查、尾保护页防越界读及多尺寸基准 |

此外，`assets/plan9-arm64/go-plan9-amd64-arm64-mapping.csv` 保留 393 条带 Go 源码出处的 `amd64 → arm64` Plan 9 指令语义映射与注意事项说明，通过 `scripts/isa_lookup.py` 按需检索。

## 新增资产要求

1. 只加入项目无关资产：新发现的高频纯函数原语（如 SHA-256、AES、Base64、Adler32）以 C Intrinsics 形式加入 `standard-kernels/` 并在 `index.json` 注册，必须通过 Go 1.16+ `c2plan9.py` 编译、保护页测试与真机差分后才可入库。
2. 禁止把具体项目快照放进 `playbooks/`：若某状态机优化有跨项目共性，将其提炼为通用参考（不含具体仓库符号与固定偏移）更新到 `playbooks/`。
