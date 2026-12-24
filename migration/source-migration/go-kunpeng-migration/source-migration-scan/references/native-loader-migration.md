# Sonic Native JIT / SL 专有流程

> 适用范围：仅当项目含 Sonic Native JIT/SL Loader 且阶段 3 选定 `generator_route == sonic-native` 时使用；常规 Plan 9 汇编走 [plan9-operator-workflow.md](plan9/plan9-operator-workflow.md)。

正文按主题拆分（规则、命令、路径与 URL 逐字搬运）：阶段 1–3 VL 探测、1.1 JIT 可行性核对与 2 工具链准备见 [native-loader-prepare.md](native-loader-prepare.md) L5-L54；3 编译与调用 `asm2arm_tool` 与 4 验证交付见 [native-loader-build.md](native-loader-build.md) L5-L67。

强制约束：
- 不得手改生成的机器码字节数组、`WORD` 编码或栈元数据（`EntryOff`、`TextSize`、`MaxStack`、`Pcsp`）。
- 模式按源架构入口的形态判定。机器码文本由 `loader.WrapGoC` 在运行时装载、带 `loader.CFunc` 元数据的是 JIT；生成的 Plan 9 `.s` 静态链接、子例程表写成入口地址加偏移的是 SL。这里的 JIT 不是类型 JIT 编译器。
- ARM64 产物按入口保留原模式，不得互换。预检把判定写在 `generators.sonic_native_mode`，阶段 3 由用户确认 `dep_sonic_native_mode`，`build`、`sonic-entry` 与 `gate` 按确认结果校验，细则见 [第 1.1 节](native-loader-prepare.md)。
- 发行版 LLVM 不可替代定制 LLVM19（须通过 `-mllvm=--go-frame` 探测）。
- 选定 JIT 或 SL 前必须完成第 1.1 节的 JIT 可行性核对；不得仅凭上游已发布的 loader 版本缺目标架构实现就判定 JIT 不可用。
- 生成任何 SVE 目标前必须探测并确认目标机 SVE 向量长度 (VL，字节)，且显式传入 `--vl=<bytes>`，严禁默认写死 `32` 或留空。
- Sonic Native 作用域（`/native/`、`/loader/` 目录与 `native_amd64` 产物，即预检 `cgo.sonic_native_c_files` 与 `plan9_asm.sonic_native_asm_files`）的实现与生成物排除出 CPG、brief、三库算子与优先级排序流程；严禁读取、移植其 amd64 汇编或机器码。
- `build --input` 的 C 源码优先取项目自带 native C 源码；缺失时按项目纯 Go 实现语义与 `atoms/primitives/` 合成，严禁参考 amd64 汇编、机器码或反汇编。
- native C 含 x86 专属 intrinsics、头或内联汇编时（预检 `cgo.sonic_native_c_adapt_files`），按阶段 3 决策 `dep_native_c_delegation` 先委托 `cpp-kunpeng-migration` 做源码级适配，适配产物必须落回项目；不得由本 Skill 自行改写 native C。
- 委托合入后先登记 `state_manager.py delegation --purpose sonic_native_c_adapt --task-dir <子任务目录> --applied-file <相对路径> --status applied`，再开始生成；缺这条记录时 `sonic-entry --status done` 直接拒绝。
- 每个入口产物用 `state_manager.py sonic-entry --pkg <包> --symbol <符号> --mode SL|JIT --status <pending|in_progress|done|skipped> --output-file <相对路径>` 登记，参数与校验见 [native-loader-build.md](native-loader-build.md) 第 3 节。

## 独立台账与门禁

- Sonic Native 目标只进 `sonic_native_targets` 台账，不写 Plan 9 的 `required_targets`，也不参与三库算子、优先级排序与算子缺口判定（其产物在 `plan9_verify_entries.py` 报告里单列「Sonic Native / asm2arm 产物」桶）。
- 阶段 5 `state_manager.py gate` 按工作流分片校验：Plan 9、Sonic Native 与 C++ 委托各查各的台账，任一不合格整仓不放行。选了 `sonic-native` 却没有任何 `sonic_native_targets` 且未登记 `skip_sonic_native` 决策时判失败。

## 核实生成源

- 预检与上游 C 识别共用[头文件和标识符规则](../../assets/c-source/x86.json)，逐层检查项目内相对路径的引号包含。需要适配的清单列出原编译单元，头文件不冒充函数入口。
- 例如入口只调用辅助函数，而被包含的头文件使用 x86 内建函数，必须核实两者。仅因入口正文没有向量指令就判定可移植会漏判。
- 这是静态线索。条件编译、宏展开的包含路径、额外搜索目录及未解析的头文件须核对真实编译参数和依赖。无法确定目标生效分支时保留待确认项，禁止凭空清单放行。
