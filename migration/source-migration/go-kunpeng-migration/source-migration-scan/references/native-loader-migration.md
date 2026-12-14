# Sonic Native JIT / SL 专有流程

> 适用范围：仅当项目含 Sonic Native JIT/SL Loader 且阶段 3 选定 `generator_route == sonic-native` 时使用；常规 Plan 9 汇编走 [plan9-operator-workflow.md](plan9/plan9-operator-workflow.md)。

正文按主题拆分（规则、命令、路径与 URL 逐字搬运）：阶段 1–3 VL 探测、1.1 JIT 可行性核对与 2 工具链准备见 [native-loader-prepare.md](native-loader-prepare.md) L5-L49；3 编译与调用 `asm2arm_tool` 与 4 验证交付见 [native-loader-build.md](native-loader-build.md) L5-L38。

强制约束：
- 不得手改生成的机器码字节数组、`WORD` 编码或栈元数据（`EntryOff`、`TextSize`、`MaxStack`、`Pcsp`）。
- Native JIT 与静态链接（SL）按入口保留原模式，不得互换；发行版 LLVM 不可替代定制 LLVM19（须通过 `-mllvm=--go-frame` 探测）。
- 选定 JIT 或 SL 前必须完成第 1.1 节的 JIT 可行性核对；不得仅凭上游已发布的 loader 版本缺目标架构实现就判定 JIT 不可用。
- 生成任何 SVE 目标前必须探测并确认目标机 SVE 向量长度 (VL，字节)，且显式传入 `--vl=<bytes>`，严禁默认写死 `32` 或留空。
- Sonic Native 作用域（`/native/`、`/loader/` 目录与 `native_amd64` 产物，即预检 `cgo.sonic_native_c_files` 与 `plan9_asm.sonic_native_asm_files`）的实现与生成物排除出 CPG、brief、三库算子与优先级排序流程；严禁读取、移植其 amd64 汇编或机器码。
- `build --input` 的 C 源码优先取项目自带 native C 源码；缺失时按项目纯 Go 实现语义与 `atoms/primitives/` 合成，严禁参考 amd64 汇编、机器码或反汇编。
- native C 含 x86 专属 intrinsics、头或内联汇编时（预检 `cgo.sonic_native_c_adapt_files`），按阶段 3 决策 `dep_native_c_delegation` 先委托 `cpp-kunpeng-migration` 做源码级适配，适配产物必须落回项目；不得由本 Skill 自行改写 native C。
