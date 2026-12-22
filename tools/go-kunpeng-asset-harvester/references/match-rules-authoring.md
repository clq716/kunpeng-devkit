# `match_rules` 编写规范与防碰撞指南

`asset_registry.py` 按声明式 `match_rules` 将 amd64 汇编函数路由到三库算子。新增或修改算子时，必须确保既能命中同类算法变体，又不会劫持任何既有算子或误伤普通业务函数。

## 1. 常用字段选择原则

| 字段 | 适用场景 | 注意事项 |
| --- | --- | --- |
| `name_tokens` | 算法专有词干（如 `crc32ieee`、`xxhash`、`bswap64`） | 避免过短的通用子串（如 `or`、`and`、`max`、`sum`、`count`） |
| `require_all_tokens` | 需要双词组合才能消歧的函数（如 `["crc32", "ieee"]`、`["ascii", "printable"]`） | 优先用于拆解近邻算子，降低误触发率 |
| `magic_constants` / `magic_constant_substrings` | 哈希、CRC、密码学与压缩中的标准多项式或初始化常量 | 最高信噪比特征，可配合 `magic_bypasses_exclude: true` |
| `isa_tags_any` / `opcodes_any` | 依赖特定硬件指令族的算子（如 `CRC32`、`AES_CRYPTO`、`PCLMULQDQ`） | 单独使用时容易过宽，常需与 `name_tokens` 或 `exclude_*` 搭配 |
| `exclude_name_tokens` / `exclude_fn_tokens` | 隔离字面重叠的兄弟算子或非目标函数 | 每新增一组兄弟算子，必须在双方双向补齐排除词 |
| `priority` | 解决合法多层覆盖的优先级（默认 100；专有精确算子 110–130；宽泛骨架 40–70） | 禁止用盲目拉高 `priority` 掩盖规则冲突 |

## 2. 高频碰撞场景与正反例

### 场景 A：子串包含劫持兄弟算子

- Bad Case：`byte-search-count` 只配置 `name_tokens: ["countbyte", "count"]`，导致 `PopcountBytes` 被劫持。
- Good Case：`byte-search-count` 补充 `exclude_name_tokens: ["popcount", "popcnt", "bitcount"]`，并将高置信组合放入 `require_all_tokens`。

### 场景 B：宽泛词干命中普通业务函数

- Bad Case：`bytes-or` 使用 `name_tokens: ["or"]`，导致 `OrderItems`、`SortRecords` 误命中。
- Good Case：使用复合词干 `["orbytes", "bytesor", "bitwiseor"]` 与 `require_all_tokens: [["or", "bytes"]]`，并经负向样本集（`OrderItems`、`Standardize`、`ProcessRequest`）验证零误报。

### 场景 C：同族不同协议格式冲突

- Bad Case：两个 LZ77 块编码器共享 `["encodeblock", "lz77"]`，路由结果随文件遍历顺序抖动。
- Good Case：通过协议特征魔数常量、包名线索和互斥 `exclude_name_tokens` 严格区分，并在 `asset_verify_gate.py` 第 4 道门禁通过全量路由回归矩阵校验。

## 3. 验收标准

1. 新算子的正向构造样本（含别名与典型变体）命中率必须为 100%。
2. 目标三库中全部既有 `kernel` 与 `skeleton` 的路由结果必须保持 0 变更、0 抢占。
3. 普通业务函数负向样本集误命中率必须为 0%。
4. 没有声明 `applicability` 的算子按 `reference-only` 入库，只要求它的构造样本出现在参考清单里；声明了 `applicability` 的按直出层核对。两类都不得把既有资产挤掉，规则见[分层与晋升](asset-abstraction-rules.md#5-分层治理与晋升协议)。
