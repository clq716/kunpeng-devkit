# 双架构多路径实现对比指南

对齐同一算法在 `amd64` 与 `arm64` 下的不同实现路径时，重点识别架构层策略变化，避免把 x86 指令机械直译为 ARM64。

## 1. 函数族聚类顺序

真实 Go 项目中，同一算子在两端常拆成不同数量的变体文件，按以下三级顺序合并为 `FunctionFamily`：

1. Go 分派图聚类：解析同包 `init()` 与 CPU 特性开关（`HasAVX2`、`HasAVX512`、`HasASIMD`、`HasCRC32`、`HasSVE`），将赋值给同一函数变量的所有汇编和纯 Go 实现归为同族。
2. 归一化符号聚类：去除架构与微架构后缀（`SSE2`/`SSE4`/`SSSE3`/`AVX`/`AVX2`/`AVX512`/`BMI2`/`NEON`/`ASIMD`/`SVE`/`SVE2`/`Arm64`/`ARM64`/`Crypto`/`PMULL`/`DotProd`/`Generic`/`PureGo`/`Ref`/`NoAsm`），大小写归一后配对。
3. 签名与常量兜底：对命名差异较大的跨文件实现，用 Go 参数类型序列与 32/64 位魔数常量交集做关联。

## 2. 四个高价值对比维度

| 维度 | amd64 典型形态 | arm64（含鲲鹏 920B）常见策略 | 沉淀落点 |
| --- | --- | --- | --- |
| 分派档位数 | 常见 3–4 档（SSE2/AVX2/AVX512/BMI2） | 通常收敛为 1–2 档（ASIMD + 可选 SVE/CRC32/DotProd） | 精简 `default_tier_order`，减少分支开销 |
| 掩码提取习语 | `VPMOVMSKB` + `TZCNT` / `BSF` | `VSHRN #4` 压窄成 64 位标量再 `RBIT+CLZ`，或 SVE 谓词 `WHILELT` + `BRKB` | 提炼 `atoms/primitives/simd_scan_ops.h` |
| 字节查表与交错访存 | `VPSHUFB` + 手动 unpack/pack | `VTBL`/`VTBX` 查表，`VLD2/3/4`、`VST2/3/4` 结构化交错访存 | 写入 `optimizations/playbooks/` 或原语 |
| 寄存器与多路展开 | 16 个向量寄存器，常 2 路展开 | 32 个向量寄存器（V0–V31），常 4 路独立累加隐藏流水线延迟 | 写入多档 `neon.c` / `sve.c` / `hw_crc32_3way.c` |

## 3. 指令习语自动映射参考

当 `arch_pair_diff.py` 输出以下高频配对且尚未录入 `atoms/isa-mapping.csv` 或原语库时，优先沉淀原子层资产：

- `PCLMULQDQ` / `VPCLMULQDQ` 对应 `PMULL` / `PMULL2`（可选 `EOR3` 三元异或）
- `CRC32B/W/L/Q` 对应 `CRC32B/H/W/X` 与 `CRC32CB/CH/CW/CX`
- `VPMADDUBSW` / `VPDPBUSD` 对应 `UDOT` / `SDOT` / `SMULL+SMLAL`
- `BSWAP` / `MOVBE` 对应 `REV` / `REV32` / `REV16`
- `POPCNT` 对应 `VCNT` + `VADDLV`（批量字节）或标量路径

## 4. 真值源绑定检查

提炼前优先确认同包是否存在 `*_generic.go`、`*_noasm.go`、`*_ref.go` 或纯 Go 默认分支：

- Good Case：双架构实现共享同一纯 Go 函数签名和 `*_test.go` 测试向量，直接提取为 `oracle_extractor.py` 差分基准。
- Bad Case：仅有汇编实现且依赖大量外部私有结构体状态，强行手写猜测版 oracle；正确做法是转为骨架或待办契约，不强行伪造独立 kernel。

## 5. 定向 Git 提交语义参考

导出 `cluster_bundle.json` 时，脚本仅对入选母本的目标 `.s` 文件运行本地 `git log -n 15 --no-merges --follow`，抽取四类高信号演化历史：

| 提交信号类别 | 核心关注点 | 沉淀落点 |
| --- | --- | --- |
| `bugfix_or_hazard` | 非对齐越界、小输入尾部越界读、寄存器踩踏、`NOSPLIT` 栈溢漏 | 抽象写入 `anti_patterns`、`solves_hazards` 与 `edge_cases` |
| `perf_evolution` | 多路展开、打包写回、指令替换（`EOR3`/`UDOT`/`PMULL`）与实测取舍 | 指导 `default_tier_order` 排序与 `playbooks/` 提炼 |
| `initial_port` | 算法变体说明、标准常量出处与关联纯 Go 回退映射 | 辅助语义校验与测试向量补充 |
| `revert_or_negative` | 因负加速或对齐开销被回退的 SIMD/SVE 尝试 | `has_revert_warning=true` 时核实收益边界，避免重走死胡同 |

降级与脱敏红线：若本地目录不含 `.git` 或为浅克隆无历史，自动跳过并标记 `available: false`；吸收演进经验时必须重写为通用工程表述，禁止把 `commit` 哈希、`PR #N`、链接或作者签名带入资产包。
