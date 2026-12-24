# Playbook: 自修改代码后的指令缓存同步（`code-patch-icache-sync`）

> 适用形态：运行时改写可执行内存中的指令后再执行（跳板热补丁、桩函数 NOP 垫改写、JIT 生成代码、动态插桩）。amd64 侧无需任何同步指令；迁移到 ARM64 后必须在跳转前插入「DSB ISH → 逐修改行 IC IVAU → DSB ISH → ISB」序列，否则偶现执行到旧指令或未定义指令。近邻边界：DMB 数据屏障（`atoms/isa-mapping.csv` N01/O01/A01）只排序数据访存，不作用于取指通道，与本范式互补、不可互替。

## 1. 何时需要

- 触发场景：改写既有函数体内的指令（跳板、桩垫）、写入全新代码并首次执行、修改可能被其它核执行到的代码页。
- amd64：串行取指模型由硬件维护取指与数据视图一致，桩改写后直接跳转是常规做法，迁移时严禁为形式对称补入无意义的同步序列。
- ARM64：指令缓存与数据缓存不自动一致，且每个核有独立取指通道；改写指令的核必须显式失效取指缓存并刷新流水线。
- 历史事故抽象：某字节码 mock 框架把桩函数实现为长 NOP 垫，运行时把垫内指令改写为跳转，amd64 上稳定工作；ARM64 上缺少指令缓存同步，多核与高负载下偶现 mock 与 reset 间歇失败。补上专用指令缓存同步函数后问题消失。遇到「amd64 正常、arm64 偶现失败」的自修改代码缺陷，优先按本范式排查。

## 2. ARM64 侧序列与 Plan 9 写法

每个改写点在最后一次数据写入之后、首次跳转之前执行：

```asm
// func syncICache(addr uintptr)，addr 为已改写指令所在行内的虚拟地址
TEXT ·syncICache(SB), $0-0
	MOVD	addr+0(FP), R3
	DSB	$0xb		// DSB ISH：写侧存储完成并对本核可见
	SYS	$0x37520, R3	// IC IVAU, R3：失效 R3 所在指令行的取指缓存
	DSB	$0xb		// 等待失效完成
	ISB	$15		// ISB SY：丢弃已取指的旧指令流水
	RET
```

- 编码实测（go1.26 arm64 汇编器）：`DSB $0xb` → `0xd5033b9f`；`SYS $0x37520, R3` → `0xd50b7523`；`ISB $15` → `0xd5033fdf`；`IC $0x37520, R5` → `0xd50b7525`（与 SYS 形式同码，IC 通用寄存器形式尚未提供变体名）。
- 命名表缺口：Go 1.26 汇编器的系统指令变体表只覆盖 DC 与 TLBI，没有 IVAU/IALLU 变体名，IC IVAU 须以 `SYS $imm, Rt` 通用形式落地。imm 为 SYSARG4(op1, CRn, CRm, op2) 系统指令字段编码，IC IVAU = SYSARG4(3, 7, 5, 1) = 0x37520；Rt 必须是寄存器，不能写立即数地址。
- 多行改写：按缓存行步进（920B 行长 64B）逐行执行 IC IVAU，全部完成后统一 DSB + ISB，不必每行都加屏障。
- 跨核合同：IC IVAU 只失效执行它的那个核。代码页可能被其它核执行时，采用完整形态：每写入行先 DC CVAU（`SYS $0x37b20, Rt`，把数据侧清理到统一点）再进入上述序列，并约定每个执行核各自执行一次本序列（内核 flush_icache_range 的通行形态）。
- C 内联对照：等价写法为 `__builtin___clear_cache(start, end)`（编译器内建，非 libc 头）；手写汇编侧严禁省略序列中的任何一步。

## 3. 验证要点

- 机器码检查：汇编产物必须同时包含 `0xd5033b9f`、`0xd50b7520 + Rt` 编号（如 R3 为 `0xd50b7523`）、`0xd5033fdf` 三类字；缺任一判不合格。
- 行为验证必须在多核真机（920B）执行 patch → sync → call 循环数千次；单核模拟或单核环境复现不了跨核陈旧取指。
- 首次调用与重改写都要覆盖：新代码页第一次跳转前完成同步；reset 后再次 mock（同段第二次改写）同样先失效再跳。
- 逐行推进必须覆盖到最后一行；跨页边界的改写按两页分别扫行，避免漏行。

## 4. 反模式与边界

anti_patterns:
- do-not-replace-icache-with-dmb：严禁用 DMB ISH/ISHST 数据屏障替代 IC IVAU，数据屏障不作用于取指通道。
- do-not-isb-only：严禁只插 ISB 不做 IVAU，流水刷新不等于取指缓存失效。
- do-not-assume-cross-core-coherence：严禁假设其它核自动看到新指令，IC IVAU 仅作用于本核。
- do-not-skip-final-isb：末尾 DSB 后省略 ISB，已取指的旧指令仍可能进入流水线。

solves_hazards:
- patched-stub-executes-stale-instruction：桩改写后偶现执行旧指令，表现为 mock/reset 间歇失败。
- jit-first-call-stale-fetch：JIT 生成代码首次调用取到陈旧或未定义指令。

edge_cases:
- 同一段指令被第二次改写（unpatch/reset）与首次改写同等对待。
- 负载越高越容易复现：失败概率与时序相关，并发压测比单功能测试更有效。
- IC IVAU 的 Rt 不要求行首对齐，行内任意地址即可；步进循环本身必须按行粒度推进。

## 5. 复用边界与路由

- 本范式是汇编级固定序列，无 kernel 与 primitive 依赖（uses_atoms 为空），不按数据算子沉淀。
- 路由词干收敛 clearicache、icacheflush、flushicache、icacheclean、icachesync 等专用名，default_tiers 仅 scalar；与数据屏障行（N01/O01/A01）及缓存维护行（C67 CLFLUSH、C68 CLDEMOTE）无路由交集。
- 后续自修改代码兄弟资产（如跨核广播失效骨架、跳板桩垫骨架）沉淀时必须与本条双向补齐排除词。

## 6. 关联资产

- 指令映射：`atoms/isa-mapping.csv` O02（自修改代码取指同步序列：无 amd64 源指令，arm64 侧 DSB ISH + 逐行 IC IVAU + DSB ISH + ISB SY）。
- 近邻：数据内存屏障家族 N01（load-acquire）、O01（MFENCE 全屏障）、A01（store-release）；缓存维护未支持族 C67（CLFLUSH）、C68（CLDEMOTE）。
