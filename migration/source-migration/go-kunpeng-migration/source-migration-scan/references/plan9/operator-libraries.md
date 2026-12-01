# ARM64 Plan 9 内核与基础设施资产索引

本索引覆盖 `$SKILL_DIR/assets/plan9-arm64/` 下全部 7 层通用资产，各文件仅在匹配对应形态时按需读取：

| 资产层 | 目录 / 文件 | 用途 | 适用触发时机 |
| :--- | :--- | :--- | :--- |
| 骨架模板 | `templates/`（17 套参数化 `.h`） | 解压、编解码、数值向量、密码存储与网络校验骨架 | `briefs.json` `matched_templates` 命中且非短存根 |
| 通用标准内核 | `standard-kernels/`（19 内核 / 52 档位） | 零宿主原语（含点积/L2、`asimddp`、汉明、RFC 1071、GF256） | 匹配对应算子或需要单调用入口 |
| 可复用积木 | `building-blocks/`（8 文件） | 含 `numeric_ops.h`、`crypto_storage_ops.h`、`codec_ops.h` 等 | 编写自定义 C 内核供 `c2plan9.py` 编译时 `#include` |
| 领域调优手册 | `playbooks/`（9 篇领域指南） | 解压、位流、解析、编解码、数值检索、密码存储 | 遇到复杂状态机或 SIMD 重构时按形态选读 1 篇 |
| 契约与测试 | `contracts/contracts.json`（48 份）与 `tests/` | 标准算子契约、差分与 `float-ulp`/保护页模板 | 执行 Step 4 验证脚本前自动或按需参照 |
| 指令映射表 | `go-plan9-amd64-arm64-mapping.csv` | amd64 到 ARM64 Plan 9 指令对照 | 手写短函数需要查指令记号时通过 `isa_lookup.py` 查询 |
| Go 运行期工具 | `go_layout_probe.py`、`flush-icache.s.tmpl` | 宿主偏移与类型校验、指令缓存同步 | 涉及宿主结构体偏移或动态机器码生成（JIT/eBPF） |

## 资产沉淀与防退化准则

1. 去项目耦合：只抽算法形态与硬件机制（以宏参数注入差异），严禁写入具体仓库名或私有结构体偏移。
2. 自测纳管：新增积木、模板或标准内核必须登记至外置自测的完整性检查与 920B 守护页验证。
3. 双档实测：合入前在 920B 实测 `scalar / neon / sve` 对比数据，有效阈值与负优化反例写回 `templates/index.json`。
4. 数据驱动扩展：扩新领域算法时在 `templates/index.json` 注册 `amd64_signals`，`brief.py` 自动匹配。
