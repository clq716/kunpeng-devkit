# ARM64 Plan 9 内核与基础设施资产索引

本索引覆盖 `$SKILL_DIR/assets/plan9-arm64/` 下全部 7 层通用资产，各文件仅在匹配对应形态时按需读取：

| 资产层 | 目录 / 文件 | 用途 | 适用触发时机 |
| :--- | :--- | :--- | :--- |
| 骨架模板 | `templates/`（4 套参数化 `.h`） | 位流、双路解码、LZ 哈希匹配标准骨架 | `briefs.json` 命中 `template:*` 且代码量 `> 120` 行 |
| 通用标准内核 | `standard-kernels/`（9 内核 / 22 档位） | 零宿主耦合标准算子直用与单调用入口 | 匹配哈希、CRC32C、字节扫描、popcount 等标准算子 |
| 可复用积木 | `building-blocks/`（5 文件） | 位流续装/打包、匹配拷贝、3 路 CRC32C、SIMD 扫描 | 编写自定义 C 内核以供 `c2plan9.py` 编译时直接 `#include` |
| 领域调优手册 | `playbooks/`（7 篇领域指南） | Huffman/LZ77/LZ 解码/哈希/加密/SIMD 扫描 | 遇到对应复杂状态机或需要首轮调优时按形态选读 1 篇 |
| 契约与测试 | `contracts/contracts.json`（42 份）与 `tests/` | 标准算子契约定义、差分与保护页模板 | 执行 Step 4 验证脚本前自动或按需参照 |
| 指令映射表 | `go-plan9-amd64-arm64-mapping.csv` | amd64 到 ARM64 Plan 9 指令对照 | 手写短函数需要查指令记号时通过 `isa_lookup.py` 查询 |
| Go 运行期工具 | `go_layout_probe.py`、`flush-icache.s.tmpl` | 宿主偏移与类型校验、指令缓存同步 | 涉及宿主结构体偏移或动态机器码生成（JIT/eBPF） |
