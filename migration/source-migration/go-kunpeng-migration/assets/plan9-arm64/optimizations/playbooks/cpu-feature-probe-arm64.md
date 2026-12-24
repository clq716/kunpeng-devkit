# Playbook: x86 CPU 特性探测在 ARM64 上的重建

> 适用形态：amd64 汇编以特性查询指令（C28 行：叶子号入 AX/CX，AX/BX/CX/DX 出四寄存器）或扩展状态查询指令（C66 行）做特性探测与运行时分派，典型封装为「叶子号入参、四寄存器出参」薄包装，调用方按叶子位拆出 AES/SHA/CRC32/SSE/AVX 能力布尔或做平台识别。ARM64 无等价指令（C28/C66 均不转换），必须按能力语义重建探测通道，严禁逐位平移叶子号。

## 1. 何时需要

- 先判断要不要重建：NEON 是 ARMv8-A 必备能力，ARM64 侧只用 NEON 时没有要探测的内容。探测结果只在 amd64 源码里使用时，按[查询函数](../../../../source-migration-scan/references/plan9/plan9-source-disposition.md)登记为不迁移，下文不适用。
- 触发场景：特性查询薄封装及其调用方出现在 amd64 独占文件中，arm64 侧整体缺失；表现为编译缺符号，或调用方把特性探测硬编码为「按 amd64 结果假设」。
- amd64：特性查询用户态直接可用，叶子位与厂商/型号即权威；扩展状态查询读 XCR0 追加判断 OS 使能，形成「特性位 && XCR0 使能」两步检查。
- ARM64：EL0 无特性查询指令；特性真相由内核经 auxv 的 AT_HWCAP/AT_HWCAP2 下发，runtime/internal/cpu 的 arm64 `Has*` 字段是同一来源的进程内副本。
- 历史事故抽象：某机密计算验签库用 amd64 汇编收集平台 CPU 信息写入证明报告，ARM64 构建因汇编缺位失败。凡「amd64 有特性分派、arm64 无探测通道」的场景都按本范式重建。

## 2. ARM64 侧重建方法

| 探测语义 | x86 侧载体 | ARM64 侧载体 |
| --- | --- | --- |
| AES 加速 | 特性查询 AES-NI 位 | AT_HWCAP 的 AES 位 |
| SHA 加速 | 特性查询 SHA 扩展位（SHA-1、SHA-256） | AT_HWCAP 的 SHA1、SHA2 位；SHA-512、SHA3、SM3、SM4 各有独立位 |
| CRC32/CRC32C 指令 | 特性查询 SSE4.2 位 | AT_HWCAP 的 CRC32 位 |
| 向量扩展与宽度 | 特性查询 + 扩展状态查询 | AT_HWCAP 的 SVE 位 + 运行时向量长度探测 |
| 厂商/微架构 | 叶子 0/1 厂商串与 family/model | /proc/cpuinfo 的 implementer/part 组合或 ISA 特性聚合 |

- 项目已依赖 `golang.org/x/sys/cpu` 时用它的 `cpu.ARM64.Has*`。否则取[预写的 Go 检测文件](../../runtime/cpu_features_arm64.go.tmpl)，把 `{{PACKAGE}}` 换成包名后放进包内（需 Go 1.16 以上），调用方写 `if cpuFeatures.SVE { ... }`。它解析 /proc/self/auxv 的 AT_HWCAP(16)/AT_HWCAP2(26)，读不到时全部按不支持处理；禁止引入 libc 依赖（如 getauxval）。探测属运行期 Go/C 层职责，Plan 9 汇编只消费探测结果，不在汇编内重造探测。
- AT_HWCAP2 是新增特性区（如 SVE2、I8MM、BF16），两张位图都要查，位号互不连续。
- 扩展状态查询语义合并：x86「特性位 && XCR0 使能」两步在 ARM64 由 HWCAP 一位承载（内核已裁决 OS 使能并掩蔽）；迁移时禁止再寻找 XCR0 等价物。
- 厂商/微架构识别：implementer（十六进制厂商 ID，如 0x41）+ part（型号 ID）组合等价于厂商串 + family/model；跨厂商 SoC 按 implementer/part 分支，禁止用型号字符串硬编码匹配。

## 3. 语义映射与回退纪律

- 叶子位与 HWCAP 位无位置对应，必须按能力语义建映射表：逐条列出调用方真正消费的特性（AES、SHA3、CRC32、SVE 等）再查 hwcap 位号；新增特性以内核 hwcap 列表为准，禁止从 x86 位号推算。
- 叶子号（如 0x1、0x7）与子叶索引只是 x86 编址，重建后的探测接口按语义命名（HasAES、HasSHA3、VectorLength），签名不再出现叶子号参数。
- 特性缺失必须回退纯 Go 路径：每个被探测特性都要有等价标量实现，分派形如 `if !HasAES { return genericPath() }`；禁止把探测失败实现为 panic 或默认开启。
- 探测结果允许缓存一次，但缓存的是覆盖所有核的最小公共特性集；禁止按首核结果假设全核同构。

## 4. 验证要点

- 位号检查：映射表中每个 hwcap 位号必须与内核 hwcap 列表一致，逐位对表核验。
- 降级验证：构造 HWCAP 为 0 的环境（老内核、降权容器），确认全部探测为假且纯 Go 回退正确、无 panic。
- 遮蔽验证：auxv 或 cpuinfo 不可读时确认读取失败走保守回退，输出不得声称「特性可用」。
- SVE 宽度验证：以运行时向量长度探测断言宽度假设，禁止按固定 512 位编译假设上线。

## 5. 反模式与边界

anti_patterns:
- leaf-as-hwcap-shift：把叶子号或特性位号当 hwcap 位号直接移位，探测结果与真实能力错位。
- msr-as-feature-bool：在 ARM64 用户态读 ID_AA64* 系统寄存器并把寄存器值当特性布尔直接返回；EL0 读取受虚拟化掩蔽与内核策略影响，值不可信。
- cache-ignore-heterogeneity：缓存首核探测结果后不处理多核异构，大/小核 SoC 上按首核能力走向量化路径。
- no-fallback-on-missing：特性缺失时不回退纯 Go 路径，直接崩溃或 panic。

solves_hazards:
- arm64-missing-symbol：amd64 独占的特性查询汇编导致 arm64 构建缺符号；以语义探测通道替代后恢复双架构构建。
- os-enable-mismatch：x86 两步检查被平移成单步导致 OS 裁决丢失；HWCAP 位已含内核裁决，语义合并解决。

edge_cases:
- HWCAP 为 0 或缺失 AT_HWCAP（老内核、降权环境）：全部按假处理，走纯 Go 回退。
- 容器内 /proc 被掩蔽：读取失败按保守回退；不得向上层报「平台不支持」。
- SVE 布尔位为真不代表向量长度固定：长度 128 到 2048 位可变，必须运行时探测后才能进宽度相关路径。
- 双位图边界：特性可能只在 AT_HWCAP2，只查第一张位图会漏判。

## 6. 复用边界与路由

- 本范式是运行期探测纪律，不产出数据算子，uses_atoms 为空，default_tiers 仅 scalar。
- 路由词干覆盖 archlevel、cpuarchlevel、cpulevel、xgetbv、havesse、haveavx、featuredetect、cpuinfo；exclude 排除 cacheline、pagesize；priority 取 60（宽泛范式档）。
- 后续同类探测簇（叶子查询薄封装与特性分派函数）一律路由到本范式，不再重复沉淀。

## 7. 关联资产

- 指令映射：`atoms/isa-mapping.csv` C28（特性查询不转换，解除条件即本范式的语义重建）、C66（扩展状态查询与控制接口）。
- 近邻：runtime/internal/cpu 的 arm64 `Has*` 系列是本范式的进程内实现载体。
