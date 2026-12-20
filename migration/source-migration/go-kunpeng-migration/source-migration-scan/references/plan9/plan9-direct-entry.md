# 整核入口与单站点骨架直调

## 跨包布局

无返回值声明以单层指针引用跨包定长整数数组、参数或结果含跨包按值整数或结构体，或生成头含跨包字段偏移时，按[布局依赖](plan9-layout-inputs.md)补证。严禁按指针宽度推断布局或可访问范围。

## 整核入口

摘要为 `standard-kernel` 且档位声明 `c_func` 时，核对原始指令图、唯一声明、完整 ABI0 帧和当前源文件。单站点须覆盖全部指令，允许分支。出口或副作用未证时不得整核替换。

```json
{"sources":["<function_id>"],"direct_asset":"<内核 ID>","target":{"asm_file":"<包>/unit_arm64.s","march":"armv8-a","tier":"scalar"}}
```

按实现填写 `tier`，省略时用默认档。`validate` 与 `materialize` 从唯一站点、声明和档位补齐 `kernel` 区域、完整证据及 C 入口。显式计划也必须用同一入口。禁止提供 `c_file`、包装器或宏覆盖。保留 Go 声明，只有实现明确声明 `native_int_result` 且签名与槽位均已核实时，单个 8 字节 `int` 结果才可由 `int64` 实现。

正例。64 位正向或反向位扫描在零值路径上用 64 覆盖未定义结果，两路合流后完整返回，按方向分别核对[最低位](../../../assets/plan9-arm64/operators/u64-lowest-set-index.json)或[最高位](../../../assets/plan9-arm64/operators/u64-highest-set-index.json)。反例。直接返回零输入的扫描结果，或零值改写为其他常量，都不得使用这两个实现。按方向分别测全零、全一、单位置位与零和非零交替的输入。单列各组耗时，核对实际调用中的零值比例。

遇到定长搬运时核对源、目标参数槽与每个字节的去向。选用[整段 32 字节反序](../../../assets/plan9-arm64/operators/reverse-bytes-32.json)前，必须确认调用方能连续读取源 32 字节、写入目标 4 个 64 位字，指针对齐满足声明。长度参数不控制原入口的访问范围，禁止擅自缩短。声明不能证明范围时，回查调用点再生成。

正例。所有读取先于首次写入，目标第 i 个字节取自源第 31−i 个字节。负例。只翻转字内顺序、重复读取一字或提前写入。核对机器指令的读写次序，差分覆盖未对齐源、原位、双向部分重叠和页边界。默认标量，按目标机上的分离、原位与部分重叠基准和调用分布决定是否改用 NEON 档。

档位 `slice_mode` 不改 Go 声明和帧。默认向 C 传基址和长度，`ptr-len-cap` 加容量。仅在独立计数和各切片范围已核实时可用 `ptr-only` 只传基址，依赖长度时禁用。必须核对原型、回执和归档重建并实测。

整核按每个档位记录 C 文件、非系统头、参数与来源，归档后独立重建。同一实现用于多个原始符号时，逐一验证每个符号的证据与帧。禁止借用另一入口的来源或变更编译依赖。

[返回首切片前缀](plan9-slice-result.md)须核对三槽和重叠时序。

## 单站点骨架直调

候选带 `entry_point` 且骨架声明 `entry_contracts` 时使用。只获得模式证据或 `partial` 结论不足以选定入口。找不到唯一入口时保留已证站点，补证或按[其他路线](plan9-brief-routes.md)实施。

## 核验范围

- 用唯一活动声明与 ABI0 类型逐槽核对。位宽和签名必须唯一选定入口。同宽多签名须登记独立组。
- 仅限单源单站点，次序已证且覆盖全部指令。默认单块。仅登记 `entry_flow=retry-on-failure` 可用[比较交换重试环](../../../assets/plan9-arm64/optimizations/playbooks/atomic-and-or-old.md)。检查对齐、读写范围、别名和所有可见副作用，不得依据裸地址、名称或一次运行猜测。
- 契约只允许无返回或单个同型整数、布尔或指针，禁止截宽、转换或重读。
- 内存操作按需读[单字读取](../../../assets/plan9-arm64/optimizations/playbooks/plain-word-read.md)、[原子按位更新](../../../assets/plan9-arm64/optimizations/playbooks/atomic-bitwise-update.md)、[原子加](../../../assets/plan9-arm64/optimizations/playbooks/atomic-add.md)、[原子比较交换](../../../assets/plan9-arm64/optimizations/playbooks/atomic-cas.md)或[原子交换](../../../assets/plan9-arm64/optimizations/playbooks/atomic-exchange.md)。不得将整数写入用于 Go 指针或绕开写屏障。

## 计划与物化

核实调用条件后，可在 [schema 2 计划](plan9-plan-records.md) 的 `entries` 中用最短写法。将下列占位值替换为摘要里的实际 ID、输出文件和已选档位。

```json
{"sources":["<function_id>"],"direct_asset":"<骨架 ID>","target":{"asm_file":"<包>/unit_arm64.s","march":"armv8-a"}}
```

`validate` 与 `materialize` 按当前资产重算唯一的 `entry_point` 与 `entry_site_id`。从宿主声明、站点和来源补齐签名、名称、适配函数和全部证据，仍执行完整的入口校验。可另列已证的 `forward_sources` 或 `address_sources`。禁止混入手写字段。无唯一站点或证据已变时须重新提取并复核。

需要显式指定适配函数名时使用[完整写法](plan9-plan-records.md)。填写 `sources`、`target`、`c_func` 和唯一 `function` 区域，注明 `skeleton`、资产、操作、`site_id` 与全部 `evidence`。省略 `c_file`、`result` 和 `consumer`。

物化按登记头的真实声明生成适配 C，只允许一次直调，原序传入全部原参数。无返回时检查状态写回，有返回时直接返回该次调用结果。禁止手写替代、包装器、覆盖宏或额外传入编译选项。

编译和归档分别核验每个入口自身的实现来源、签名、适配 C 和编译依赖的摘要。若同名项目头遮挡登记头，必须排除冲突后重新物化和验证。不得借用其他入口的编译记录。

正例。独占一个完整交换站点，调用方已证自然对齐，返回本次交换读出的原值。反例。只取函数尾部的交换站点，或在交换后再读一次内存。两者均不得整体直调。
