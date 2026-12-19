# 单站点骨架直调

候选带 `entry_point` 且骨架声明 `entry_contracts` 时使用。只获得模式证据或 `partial` 结论不足以选定入口。找不到唯一入口时保留已证站点，补证或按[其他路线](plan9-brief-routes.md)实施。

## 核验范围

- 用当前活动文件、唯一宿主声明和完整 ABI0 帧核验参数、结果槽与目标同型。每个位宽只允许一个入口，必须同时匹配签名。
- 只接受一个有完整指令次序的源函数、单块、单站点。证据覆盖全部指令。检查调用处对齐、可读写范围、别名和所有可见副作用，不得依据裸地址、名称或一次运行猜测。
- 逐个核对要求的结果。只允许无返回或单个固定宽度无符号整数或布尔值同型直接返回，禁止截宽、转换或重读。
- 内存操作按需读[原子按位更新](../../../assets/plan9-arm64/optimizations/playbooks/atomic-bitwise-update.md)、[原子加](../../../assets/plan9-arm64/optimizations/playbooks/atomic-add.md)、[原子比较交换](../../../assets/plan9-arm64/optimizations/playbooks/atomic-cas.md)或[原子交换](../../../assets/plan9-arm64/optimizations/playbooks/atomic-exchange.md)。不得将整数写入用于 Go 指针或绕开写屏障。

## 计划与物化

按[生成记录](plan9-plan-records.md)填写 `sources`、`target`、`c_func` 和唯一 `function` 区域，注明 `skeleton`、资产、操作、`site_id` 与全部 `evidence`。省略 `c_file`、`result` 和 `consumer`。

物化按登记头的真实声明生成适配 C，只允许一次直调，原序传入全部原参数。无返回时检查状态写回，有返回时直接返回该次调用结果。禁止手写替代、包装器、覆盖宏或额外传入编译选项。

编译和归档分别核验每个入口自身的实现来源、签名、适配 C 和编译依赖的摘要。若同名项目头遮挡登记头，必须排除冲突后重新物化和验证。不得借用其他入口的编译记录。

正例。独占一个完整交换站点，调用方已证自然对齐，返回本次交换读出的原值。反例。只取函数尾部的交换站点，或在交换后再读一次内存。两者均不得整体直调。
