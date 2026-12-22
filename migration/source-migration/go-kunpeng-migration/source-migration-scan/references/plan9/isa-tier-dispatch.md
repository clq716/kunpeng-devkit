# 多档位项目迁移参考（amd64 分层 → arm64 档位重建）

> 适用场景：宿主包按 `GOAMD64`/`ArchLevel`、`avx2/bmi2/avx512` 多变体分发或重构硬件特性探针时查阅。
> 阶段 4 仍按算子先验直出单一档位；本篇的多档位与多候选对比只在阶段 5 ABBA 出现退化后进行。
> 同族变体由 `plan9_match.py` 归组，指令等价写法可用 `scripts/isa_lookup.py` 查询。

## 1. AArch64 ISA 事实与安全降档链
- ARMv8-A 强制包含 NEON（ASIMD），SVE 是叠加在 NEON 之上的可选扩展，不存在“有 SVE 无 NEON”的硬件；分派链 `纯 Go (L0) → NEON (L1) → SVE VLA (L2)` 单调安全。
- `CRC32` / `AES` / `PMULL` / `LSE` 属于正交特性，必须独立探测 `HWCAP` 并单独守卫，不可挂在 SVE/NEON 档位整数下。
- SVE 探测回退：部分容器或沙箱会屏蔽 `AT_HWCAP` 导致 `cpu.ARM64.HasSVE` 误报 `false`，回退探测实现见 [go116-word-encoding.md](go116-word-encoding.md) §4。

## 2. 源侧多档位识别与去重（不逐档通读）
- `plan9_match.py` 按源端证据归组。剥离 `_amd64`/`_bmi2`/`_avx2`/`_avx512`/`_archv*` 聚成 `variant_family`，选清晰度最高变体为 `primary`，将纯 x86 指令集后缀标为 `redundant-x86-tier`。
- ARM64 只需迁移 `primary` 并在 Go 侧合流分派。
- 未接线死变体与函数变量盲区：未从任何 Go 宿主可达的变体默认标为非活跃；若宿主通过 `init()` 赋值或 `switch` 分派（CPG 未追踪函数指针），需人工核对实际调用入口，防止漏迁或误迁。
- 归组边界：`safe`、`unsafe`、`overrun` 等独立语义变体不分族。`redundant-x86-tier` 的两个路线均为 `skip-redundant-x86-tier`。仅当 `briefs` 行数等于 `function_count` 才复算分组；单行或缺成员时不增加跳过结论，也不沿用旧角色。

## 3. ARM64 目标阶梯构建原则
- 保留原有接口，内部按实测重排：保留编译期 build tag + 档位阈值直接调用分派与 `noasmtest`/`noasm`/`purego` 负向回退约定（禁热路径函数变量钩子）；不强求与 amd64 一一对应档数。
- 逐路径按实测择优：宽 SIMD/SVE 未胜出时，保留紧凑零帧标量或单调用 ARM64 `.s` 档位；同函数行为等价的变体共享单个 `.s` 符号，避免重复生成机器码浪费 I-Cache。
- 实测判定与分派核对：向量候选必须验证负向标签构建（`noasm`/`noasmtest`/`purego`）可用且 `go tool nm` 确认 `.abi0` 符号真实链接生效；不同输入规模互有胜负时，通过运行时长度阈值分派切换。
