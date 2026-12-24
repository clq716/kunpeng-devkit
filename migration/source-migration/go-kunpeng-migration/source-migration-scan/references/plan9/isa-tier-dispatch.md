# 多档位项目迁移参考（amd64 分层 → arm64 档位重建）

> 适用场景：宿主包按 `GOAMD64`/`ArchLevel`、`avx2/bmi2/avx512` 多变体分发或重构硬件特性探针时查阅。
> 阶段 4 仍按算子先验直出单一档位；本篇的多档位与多候选对比只在阶段 5 ABBA 出现退化后进行。
> 同族变体由 `plan9_match.py` 归组，指令等价写法可用 `scripts/isa_lookup.py` 查询。

## 1. AArch64 ISA 事实与安全降档链
- ARMv8-A 强制包含 NEON（ASIMD），SVE 是叠加在 NEON 之上的可选扩展，不存在“有 SVE 无 NEON”的硬件；分派链 `纯 Go (L0) → NEON (L1) → SVE VLA (L2)` 单调安全。
- `CRC32` / `AES` / `PMULL` / `LSE` 属于正交特性，必须独立探测 `HWCAP` 并单独守卫，不可挂在 SVE/NEON 档位整数下。
- SVE 探测回退：部分容器或沙箱会屏蔽 `AT_HWCAP` 导致 `cpu.ARM64.HasSVE` 误报 `false`，回退探测实现见 [go116-word-encoding.md](go116-word-encoding.md) §4。
- 需要按特性分派时，优先用项目已依赖的 `golang.org/x/sys/cpu`，否则复制 `assets/plan9-arm64/runtime/cpu_features_arm64.go.tmpl`，替换 `{{PACKAGE}}`。它从系统读取特性位，读不到时全部为假。探测放在 Go 侧，不写成汇编。

## 2. 源侧多档位识别与去重（不逐档通读）
- `plan9_match.py` 剥离 `SSE4`、`AVX2`、`AVX512`、`BMI2`、`ArchV3`、`amd64` 一类后缀得到 `variant_family`。同一个包里族名和 Go 签名都相同的变体归为一组，可以分在不同文件。
- 每组只留一个 `primary` 作参考，其余标为 `redundant-x86-tier`，不必阅读，也不写依据。参考依次取：用 AES、SHA、无进位乘法指令的版本（ARM64 有对应指令）、128 位向量版（与 NEON 同宽）、256 位版、标量版、BMI 版、AVX-512 版。
- 只迁移 `primary`，默认生成 NEON。计划的 `march` 含 `sve` 时，冗余的 AVX-512 版会作为谓词写法的补充参考给出。冗余档位的源符号由 `materialize` 记入 `merged_sources`，随参考一起登记。
- 只用 `V1`、`V3`、`V4` 区分时，指令集与 GOAMD64 级别吻合才合并：`V3` 用 AVX2，`V4` 用 AVX-512。不吻合时视为算法版本，各自迁移。
- 名字没有档位后缀的同族函数、无参数的查询函数，以及签名不同的函数，都不会并入。
- 未接线死变体与函数变量盲区：未从任何 Go 宿主可达的变体默认标为非活跃；若宿主通过 `init()` 赋值或 `switch` 分派（CPG 未追踪函数指针），需人工核对实际调用入口，防止漏迁或误迁。
- 归组边界：`safe`、`unsafe`、`overrun` 等独立语义变体不分族。`redundant-x86-tier` 的两个路线均为 `skip-redundant-x86-tier`。仅当 `briefs` 行数等于 `function_count` 才复算分组；单行或缺成员时不增加跳过结论，也不沿用旧角色。

## 3. ARM64 目标阶梯构建原则
- 保留原有接口，内部按实测重排：保留编译期 build tag + 档位阈值直接调用分派与 `noasmtest`/`noasm`/`purego` 负向回退约定（禁热路径函数变量钩子）；不强求与 amd64 一一对应档数。
- 逐路径按实测择优：宽 SIMD/SVE 未胜出时，保留紧凑零帧标量或单调用 ARM64 `.s` 档位；同函数行为等价的变体共享单个 `.s` 符号，避免重复生成机器码浪费 I-Cache。
- 实测判定与分派核对：向量候选必须验证负向标签构建（`noasm`/`noasmtest`/`purego`）可用且 `go tool nm` 确认 `.abi0` 符号真实链接生效；不同输入规模互有胜负时，通过运行时长度阈值分派切换。
