# 多档位项目迁移参考（amd64 分层 → arm64 档位重建，按需读取）

> 适用场景：宿主包按 `GOAMD64`/`ArchLevel`、`avx2/bmi2/avx512` 多变体分发或需要硬件特性探针重构时查阅。同族变体去重已由 `scripts/plan9-cfg/brief.py` 自动完成；指令等价写法用 `scripts/isa_lookup.py` 查询 CSV，P0 门禁见 [p0-experiments.md](p0-experiments.md)。

## 1. AArch64 ISA 事实与安全降档链
- **ARMv8-A 强制包含 NEON（ASIMD）**，SVE 是叠加在 NEON 之上的可选扩展，不存在“有 SVE 无 NEON”的硬件；因此分派链 **`纯 Go (L0) → NEON (L1) → SVE VLA (L2)`** 单调安全。
- `CRC32` / `AES` / `PMULL` / `LSE` 属于正交特性，必须**独立探测 `HWCAP`** 并单独守卫，不可挂在 SVE/NEON 档位整数下。
- **SVE 探测回退**：部分容器/沙箱可能屏蔽 `AT_HWCAP`，导致 Go `cpu.ARM64.HasSVE` 误报 `false`；真实支持 SVE 的环境可辅以 `/proc/cpuinfo` `Features` 行或 `prctl(PR_SVE_GET_VL)` 交叉校验。

## 2. 源侧多档位识别与去重（不逐档通读）
- **CPG 自动归组（`brief.py`）**：自动剥离 `_amd64`/`_bmi2`/`_avx2`/`_avx512`/`_archv*` 聚成 `variant_family`，选定清晰度最高（通常 SSE/AVX2/baseline）为 `primary`，将纯 x86 专用指令集后缀标为 `redundant-x86-tier`——ARM64 只需迁移 `primary` 并在 Go 侧合流分派。
- **未接线死变体与函数变量盲区**：未从任何 Go 宿主可达的变体默认标为非活跃；若宿主通过 `init()` 赋值或 `switch` 分派（CPG 未追踪函数指针），需人工核对实际调用入口，防止漏迁或误迁。

## 3. ARM64 目标阶梯构建原则
- **合同同构、内部按实测重排**：保留编译期 build tag + 档位阈值直接调用分派与 `noasmtest`/`noasm`/`purego` 负向回退契约（禁热路径函数变量钩子）；**不强求与 amd64 一一对应档数**。
- **逐路径按实测择优**：某路径若纯 Go 已最快（如部分编码档位在鲲鹏 920 反超旧 N1 手写 asm）或仅有某档位胜出，仅保留实测胜出档；无须为同一函数编译两份完全等价的 `.s`（Go 侧共享单符号，避免 I-Cache 浪费）。
- **真机裁决与分派核对**：向量候选必须验证降级回退可用且 `go tool nm` 确认 `.abi0` 符号真实链接生效；不同输入规模互有胜负时，通过运行时长度阈值分派收口。
