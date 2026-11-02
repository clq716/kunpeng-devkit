# 独立 C/C++ 委托与 Sonic Native 适配

仅在发现独立 C/C++ 源码或 Native 生成物（Loader JIT、工具生成的静态链接汇编）时读取。本文补充阶段 2、4、5 的来源分流，不改变六阶段编排、Go 文件内 CGO 处理或手写 Plan9 汇编迁移方法。

## 1. 来源识别与阶段 2 记录

先区分来源，再使用常规兼容性规则。覆盖项目源码、实际选用的依赖模块、vendor 和 replace 指向的源码；不能只查看 go.mod 中的模块名或 `.s` 后缀。

| 来源 | 判断依据 | 迁移归属 |
|---|---|---|
| 独立 C/C++ | 独立 `.c` / `.cc` / `.cpp` / `.cxx` 及关联头文件、构建目标 | §2 委托 C/C++ Skill，包括 Native 生成链中的源文件 |
| Native JIT | Native 源码/生成命令、ARM/x86 机器码字节数组、Loader 注册及调用链 | §2 迁移源代码后，按 §3～§4 以 JIT 模式重新生成并接回 Loader |
| Native 静态链接 | Native 源码/生成脚本、工具生成的 Plan9 汇编及 Go 声明/静态绑定 | §2 迁移源代码后，按 §3～§4 以 SL 模式重新生成，保留静态调用 |
| Go 文件内 CGO | `import "C"` 前的 C 代码、Go 绑定和 `#cgo` 指令 | 原有 CGO 流程，策略与示例不变 |
| 手写 Plan9 | 手写 `TEXT ... (SB)` 等及对应 Go 声明 | 原有 Plan9 流程及共享参考不变 |

可用以下线索定位，再追踪导入别名、封装函数与实际构建选择；命中仅是线索，不把普通字节数组或无关的 `Load` 函数判为机器码：

```bash
rg -n 'sonic/loader|WrapGoC|loader\.Load|loader\.CFunc|_text_arm64|_text_amd64|asm2arm|asm2asm|go:generate|go:linkname|--goproto' "$PROJECT_ROOT"
rg --files "$PROJECT_ROOT" -g '*.c' -g '*.cc' -g '*.cpp' -g '*.cxx' -g '*.h' -g '*.hpp' -g '*.tmpl'
```

对已解析出的实际依赖源码目录做同样检查。Loader 可以把全部机器码放进 `.go` 字节数组：即使没有 `import "C"` 或 `.s`，也不能归入“纯 Go 必定兼容”或从报告省略。免检清单可免重复兼容性调查，但不能替代当前版本、架构产物与生成链核对；计划切换的依赖在阶段 3 切换后还要核对实际源码。

在既有依赖分析报告中逐项记录：源文件/函数 → 生成命令与模板/Go 声明 → 产物 → Loader 或静态调用入口；注明原模式是 JIT 还是静态链接，混合项目按入口分别记录。记录目标包、签名、源头目录及命名样例、amd64/arm64 构建选择、Go/Loader 版本、CPU 特性、NEON 基础实现、可用专属 SVE 实现覆盖的入口、工具链和已知缺口。独立 C/C++ 列出允许委托修改的文件与构建目标。无法取得必需源码、JIT 的 ARM64 Loader 不兼容或工具条件不明确的项写入原有待确认项；没有专属 SVE 实现不阻塞 NEON 路径。此阶段不迁移、不构建工具、不生成代码。

按生成来源区分静态 Native 与手写 Plan9，不能仅凭 `.s` 后缀、`TEXT` 或 `go:linkname` 判定归属。CGO 的静态库链接仍属原 CGO 流程，不是这里的 SL 模式。

## 2. 限域委托 cpp-kunpeng-migration

读取 [C/C++ Skill 主入口](../../../cpp-kunpeng-migration/SKILL.md) 和其 [扫描适配流程](../../../cpp-kunpeng-migration/source-migration-scan/source-migration-scan.md)，以子 agent 执行**Go 阶段 4/5 内的 C/C++ 扫描适配子任务**。不重启 C/C++ 的完整六阶段流程。

委托前 Go 主流程已完成本轮扫描并取得报告。传入以下上下文，路径使用绝对路径：

| 输入 | 约束 |
|---|---|
| 源码目录、允许修改的文件/目标 | 只包括独立 C/C++、关联头文件和必要 Native 构建配置；不包含 Go 内嵌 CGO、手写 Plan9、Native 生成物 |
| 目标环境与依赖结论 | CPU/OS/工具链、现有扫描证据、阶段 3 已确认的逐项策略 |
| 源头代码风格 | 提供待迁移模块目录、同类架构实现与命名样例；新增文件、函数、类型和变量沿用其组织、大小写及前后缀，不重命名无关既有接口 |
| C/C++ Skill 根目录 | 子任务 `SKILL_DIR` 指向 `cpp-kunpeng-migration`，不能沿用 Go 的同名变量 |
| 子任务工作目录与源码副本 | 子任务 `WORK_DIR`、`PROJECT_ROOT` 独立于 Go 父流程；父流程路径不重绑定 |
| 加速约束 | 对 Native 保留原生 SIMD 热路径和原 JIT/静态接口；NEON 为必备路径，仅适配已有可用专属 SVE 实现覆盖的入口，不强行新增 SVE，不允许禁用或标量降级 |

1. 按 C/C++ Skill 约定在 `/opt/kunpeng-migration/source-migration/cpp-kunpeng-migration/tasks` 下创建唯一任务目录，完整复制本次委托的源码根目录，保留隐藏文件、符号链接、权限和构建上下文。保存委托开始时的不可变源码快照及文件清单；子任务仅修改副本中的允许范围。依赖位于另一个源码根时单独委托并记录目标路径，不直接写共享模块缓存。
2. 复用父流程已有环境/依赖结论与用户决策，只运行 C/C++ 扫描适配子流程。对同一已确认的 C/C++ 项显式映射 `SIMD_STRATEGY` → `AVX_STRATEGY`（`neon` / `ksl` / `disable`），不将 Go 内嵌 CGO 的策略自动套给别的源文件；Native 不能接受 `disable`。所需新决策返回 Go 主编排，子任务不直接提问。
3. 使用独立报告、日志和决策文件；不得覆盖 Go 的报告或阶段状态。保存限域任务的路径、输入和进度以便恢复，不伪造独立六阶段全部完成。全项目构建验证和总结仍由 Go 主流程承担。
4. 回传**相对委托开始时快照**的源码补丁、修改文件/目标、扫描报告、策略、必要链接参数及未解决项。不能直接用仓库 HEAD 的 diff 充当委托补丁，否则会混入用户已有修改；排除构建产物、二进制和报告。
5. Go 主编排核对路径白名单及当前文件与快照的基线关系，先检查补丁可应用性，再合入相应源码目录。基线变化或冲突先处理，禁止整目录覆盖。依赖源码采用原有可写副本/依赖替换流程接入构建。
6. 将子任务目录、文件归属、补丁、未解决项及后续生成要求写入既有 `fix_history.txt` / `source_changes.txt`。阶段 5 的独立 C/C++ 错误按该记录再次委托。

## 3. 远程获取工具与独立构建

工具来自 [BoostKit sonic 的 asm2arm_tool](https://gitcode.com/boostkit/sonic/tree/f5427d00284373ef9cc2930e7579143f67e4eadb/tools/asm2arm_tool)，从 `https://gitcode.com/boostkit/sonic.git` 按固定提交 `f5427d00284373ef9cc2930e7579143f67e4eadb` 获取到 `$WORK_DIR/downloads/`，不跟随浮动分支。Skill 只保留获取和调用说明，不携带工具源码、校验清单或构建产物。保留下载仓库中的上游 README、Apache-2.0 LICENSE 和源码声明，不修改上游工具。

工具输入是 **ARM64 汇编**，不会把 x86 指令或 C/C++ 算法自动迁移到 ARM。上游 README 包含完整 Sonic 仓库的构建/测试说明；本流程使用以下独立构建和参数化调用，不直接运行上游批量生成脚本。该脚本有固定目录假设，并同时生成 JIT/SL 多种模式，不能直接套用目标项目。

构建需 CMake ≥ 3.16、支持 C++17 的编译器及 LLVM19 的 clang/lld 开发库。普通发行版 LLVM19 不等同于支持 `go-frame` 的定制版本。使用 [kitex-contrib/llvm-project](https://github.com/kitex-contrib/llvm-project/tree/b1facfe9bd0e0d7fe78648807e835c1ed56487a0) 的 `hw_dev` 来源提交 `b1facfe9bd0e0d7fe78648807e835c1ed56487a0`；已有安装须核实相同来源与功能后复用。缺少依赖时报告准备项，不能改用普通 Clang 绕过 ABI 要求。

以下为在具备条件的 Linux/arm64 构建机上的命令；下载、构建和安装全部位于迁移工作目录。按资源设置 `SONIC_BUILD_JOBS`，默认 2。仅对新的空源码目录执行初始化；已有目录须核对远程 URL、固定提交和工具文件无本地修改后复用，跳过初始化/获取步骤，不覆盖。下载失败、提交不可用或已有副本不符时记录阻塞，不改取最新分支。

```bash
SONIC_REPO_URL=https://gitcode.com/boostkit/sonic.git
SONIC_COMMIT=f5427d00284373ef9cc2930e7579143f67e4eadb
SONIC_REPO_DIR="$WORK_DIR/downloads/boostkit-sonic-$SONIC_COMMIT"
SONIC_TOOL_DIR="$SONIC_REPO_DIR/tools/asm2arm_tool"
SONIC_LLVM_SRC="$WORK_DIR/downloads/sonic-llvm"
SONIC_LLVM_BUILD="$WORK_DIR/build/sonic-llvm"
SONIC_LLVM_INSTALL="$WORK_DIR/build/sonic-llvm-install"
SONIC_TOOL_BUILD="$WORK_DIR/build/sonic-asm2arm"
SONIC_LLVM_COMMIT=b1facfe9bd0e0d7fe78648807e835c1ed56487a0
SONIC_BUILD_JOBS=${SONIC_BUILD_JOBS:-2}

git init "$SONIC_REPO_DIR"
git -C "$SONIC_REPO_DIR" remote add origin "$SONIC_REPO_URL"
git -C "$SONIC_REPO_DIR" fetch --depth=1 origin "$SONIC_COMMIT"
git -C "$SONIC_REPO_DIR" sparse-checkout init --cone
git -C "$SONIC_REPO_DIR" sparse-checkout set tools/asm2arm_tool
git -C "$SONIC_REPO_DIR" checkout --detach "$SONIC_COMMIT"
test "$(git -C "$SONIC_REPO_DIR" remote get-url origin)" = "$SONIC_REPO_URL"
test "$(git -C "$SONIC_REPO_DIR" rev-parse HEAD)" = "$SONIC_COMMIT"
test -z "$(git -C "$SONIC_REPO_DIR" status --porcelain --untracked-files=all -- tools/asm2arm_tool LICENSE)"
test -f "$SONIC_TOOL_DIR/src/CMakeLists.txt"
test -f "$SONIC_TOOL_DIR/scripts/link.ld"
test -f "$SONIC_REPO_DIR/LICENSE"

git init "$SONIC_LLVM_SRC"
git -C "$SONIC_LLVM_SRC" remote add origin https://github.com/kitex-contrib/llvm-project.git
git -C "$SONIC_LLVM_SRC" fetch --depth=1 origin "$SONIC_LLVM_COMMIT"
git -C "$SONIC_LLVM_SRC" checkout --detach "$SONIC_LLVM_COMMIT"
test "$(git -C "$SONIC_LLVM_SRC" rev-parse HEAD)" = "$SONIC_LLVM_COMMIT"

cmake -S "$SONIC_LLVM_SRC/llvm" -B "$SONIC_LLVM_BUILD" \
  -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$SONIC_LLVM_INSTALL" \
  -DLLVM_ENABLE_PROJECTS='clang;lld' -DLLVM_ABI_BREAKING_CHECKS=FORCE_OFF
cmake --build "$SONIC_LLVM_BUILD" --parallel "$SONIC_BUILD_JOBS"
cmake --install "$SONIC_LLVM_BUILD"
cmake -S "$SONIC_TOOL_DIR/src" -B "$SONIC_TOOL_BUILD" \
  -DCMAKE_BUILD_TYPE=Release -DLLVM_DIR="$SONIC_LLVM_INSTALL/lib/cmake/llvm"
cmake --build "$SONIC_TOOL_BUILD" --parallel "$SONIC_BUILD_JOBS"
"$SONIC_TOOL_BUILD/asm2arm_tool" --help
```

逐条检查命令退出码，任一步失败即停止后续生成。Sonic 稀疏检出保留工具目录和仓库根文件，不初始化无关子模块；将实际仓库 URL、提交、下载路径与校验结果记录到既有 `fix_history.txt`。工具使用 LLVM/lld 库，链接 `lldELF` / `lldCommon` 以及 pthread、dl、z；缺失时修复同一工具链的安装。不要执行完整 Sonic 测试来替代目标项目检查。

## 4. Native → ARM64 汇编 → 原 JIT/静态调用链

### 4.1 生成前提与加速约束

先完成 §2 的源码迁移，核对原算法、签名、数据布局和 SIMD 热路径。按入口保留原调用模式：JIT 继续走 Loader，静态 Native 继续静态链接，不擅自互换。以源文件及变体为单位记录完整生成命令和工具版本；保留 amd64 原实现与构建入口。

对 Native 的“理论性能不劣化”按以下实现约束判断：保留原生函数与 SIMD 加速、原 JIT/静态调用机制和优化编译参数；不新增 CGO 调用、不替换为纯 Go/标量实现、不禁用热路径。保持算法和关键内存操作，不能仅凭“用了 SIMD”就认定等价。实际吞吐量仍需目标机基准测试，本文不承诺跨 CPU 的数值性能相同。

**NEON 保底，SVE 按需**：迁移的每个入口都要提供 NEON 路径；核对专属 SVE 源码、接口及生成链，存在可用实现时再生成 SVE。未覆盖的入口保留 NEON，不强行新增 SVE 实现或创建空包。SIMDe 等兼容层也须确认没有编译成标量回退。SVE 向量长度由官方工具及配套生成配置处理，沿用其必要参数（包括适用的 `--vl`），Skill 不增加独立的向量长度探测、匹配或控制逻辑。

**沿用源头风格**：新增包、目录、文件、函数、方法、类型和变量参照待迁移模块及相邻同类实现，保持组织、命名、大小写、前后缀与接口风格一致。源头按 `avx`、`sse` 分包时，在同层级新增 `neon`、按需新增 `sve`，例如 `avx.Decode`、`sse.Decode` 对应 `neon.Decode`、`sve.Decode`；源头在同包内区分架构时沿用其文件和符号约定，不强行拆包。通过源码、模板、`--package` 和输出目录对齐命名，同时保持工具要求的入口、固定生成后缀及 ABI 绑定；不为统一风格改写转换器。

### 4.2 编译 ARM64 汇编

使用同一定制 Clang。按原生成链保留优化等级（上游采用 `-O3`）、Go ABI 保留寄存器和栈约束；不要降到 `-O0` / `-O1`。以下是 NEON C 源码的命令骨架，先设置源文件、独立中间输出目录及项目真实 include/宏参数；所有占位参数来自阶段 2 和 C/C++ 委托结果，不复制 Sonic 的私有目录。

```bash
SONIC_CLANG="$SONIC_LLVM_INSTALL/bin/clang"
# NATIVE_SOURCE：已适配的 C 源码绝对路径
# NATIVE_ASM：工作目录中以实际 C ABI 入口符号命名的 .s 输出绝对路径
# NATIVE_CPPFLAGS：按目标项目配置的 Bash 参数数组，例如 (-I "$NATIVE_INCLUDE")
"$SONIC_CLANG" --target=aarch64-linux-gnu \
  -g0 -fverbose-asm -fstack-usage -fsigned-char -Wa,--no-size-directive \
  -fno-ident -fno-jump-tables -ffixed-x28 -ffixed-x9 \
  -mllvm=--go-frame -mllvm=--enable-shrink-wrap=0 -mno-red-zone \
  -fno-stack-protector -nostdlib -O3 -fno-asynchronous-unwind-tables \
  -fno-builtin -fno-exceptions -march=armv8-a+simd \
  "${NATIVE_CPPFLAGS[@]}" -S -o "$NATIVE_ASM" "$NATIVE_SOURCE"
```

对存在专属 SVE 实现的入口，使用该源码/宏分支另行编译，按所需特性调整 `-march`，移除上述 NEON 示例的 `-mllvm=--enable-shrink-wrap=0`，并沿用官方 SVE 生成参数 `-mllvm -disable-constant-hoisting -fno-addrsig -no-integrated-as`；`-D__SVE__` 仅在目标源码使用该宏选择 SVE 时设置，AES 也仅在源码需要且运行分发会检查该特性时启用。不能仅给 NEON 代码增加 SVE 编译参数或改名就认定有专属 SVE 实现。跨环境生成须配置目标 sysroot/include，不能链接宿主库。C++ 源码使用对应语言前端，核对导出符号与调用约定；有 C++ runtime、外部函数/重定位依赖时先确认工具及原调用链能表达并解析，不能改为 CGO 兜底。

输入 `.s` 的文件 stem 必须与 ELF 中实际入口函数符号完全一致，例如 `skip_one.s` 对应 `skip_one`；不能只给输入文件追加 `_neon` / `_sve` 而不匹配实际符号。两变体使用各自的中间目录，按源头组织方式隔离同名入口或沿用已有符号区分方式，避免覆盖和冲突。调用前核对汇编导出符号、模板/Go 声明与 Loader/静态绑定；C++ 须明确名字修饰和 C ABI 导出。工具按 stem 查找入口，缺少匹配入口时不会可靠地返回正常诊断，必须在生成前拒绝该输入。

### 4.3 按原模式生成与接入

使用目标项目的模板/Go 声明、类型和包名；Sonic 自带模板可能引用其 `internal` 包，不能复制给其他模块。[官方两种机制说明](https://www.hikunpeng.com/developer/techArticles/20260529-4?envFlag=1) 区分了动态 Wrapper 和静态 Linkname；按原入口机制选择工具模式，不因为工具同时支持两种模式就互换。

| 原调用模式 | 参数化输入 | `input.s` 的预期生成物 | 接入要求 |
|---|---|---|---|
| JIT | `--mode JIT --tmpl <目标模板>` | `input.go`、`input_subr.go`、`input_text_arm64.go` | 保留 Loader/WrapGoC 注册和调用 |
| 静态 Native | `--mode SL --goproto <目标 Go 函数声明文件>` | `input_subr_arm64.go`、`input_arm64.s` | 保留配套 Go 声明、原静态绑定和调用；声明文件是输入，不是工具自动生成的第三个产物 |

JIT 须确认实际解析到的 Loader 支持 ARM64 和当前 Go runtime/ABI：BoostKit Sonic 的 loader 是单独模块，父模块替换不会自动继承依赖中的 `replace`，须核对消费项目实际采用的 loader 版本/替换路径。JIT 模板必须有独占一行、精确匹配的 `package {{PACKAGE}}`；工具仅替换该行并复制其后内容，不展开其他占位符，且丢弃此前所有行。固定的 `package foo` 会导致空产物。接入时恢复目标要求的版权声明和构建标签，并核对函数及 Loader 绑定名。

静态模式须准备与 Native 入口、签名和 ABI 对应的目标 Go 声明文件，保留原有包装和静态绑定，不将生成的 Plan9 汇编转入手写汇编流程。NEON/SVE 的调用接口一致，按源头的包或符号规则区分实现。

每个入口、变体和原调用模式使用本轮独立、空的输出目录，避免覆盖或把旧产物当成生成成功。以下变量由已核对的生成链设置；每次只运行对应的模式分支：

```bash
# NATIVE_OUTPUT：本轮空输出目录；NATIVE_PACKAGE：沿用源头风格的目标包名
# NATIVE_MODE：该入口原模式 JIT 或 SL；NATIVE_TEMPLATE / NATIVE_GOPROTO：该模式对应的目标输入
# NATIVE_FEATURE_ARGS：Bash 数组，沿用该变体的官方生成配置及所需特性参数（SVE 包括适用的 --vl）
mkdir -p "$NATIVE_OUTPUT"
case "$NATIVE_MODE" in
  JIT) NATIVE_MODE_ARGS=(--mode JIT --tmpl "$NATIVE_TEMPLATE") ;;
  SL) NATIVE_MODE_ARGS=(--mode SL --goproto "$NATIVE_GOPROTO") ;;
  *) echo "未知 Native 调用模式，停止生成" >&2; exit 1 ;;
esac
"$SONIC_TOOL_BUILD/asm2arm_tool" "${NATIVE_MODE_ARGS[@]}" \
  --source "$NATIVE_ASM" --output "$NATIVE_OUTPUT" \
  --link-ld "$SONIC_TOOL_DIR/scripts/link.ld" \
  --package "$NATIVE_PACKAGE" \
  "${NATIVE_FEATURE_ARGS[@]}"
```

检查该模式的全部预期产物非空、Go 文件语法可解析，核对包名、导出函数及签名；SL 另核对生成汇编与声明的符号绑定，并在阶段 5 验证汇编和链接。仅退出码为 0 或打印 `ALL DONE` 不够：上游部分模板/元数据写出失败不会传到最终退出码。缺少文件、模板未展开或元数据缺失时保留日志并停止接入，不能用另一变体生成成功掩盖失败。

JIT 的 `input.go`、`input_subr.go` 没有 arm64 文件名后缀，生成标签也不足以隔离架构。两种模式均须沿用目标已有隔离，并按需补齐生成文件和配套声明的 `arm64` 与原有 OS/`!noasm`/`!appengine` 等约束的交集，保持新旧构建标签一致；**普通目录名包含 arm64 或命名为 neon/sve 不代表 Go 自动隔离该包**，仍须检查导入选择与文件约束。对工具生成的机器码和元数据文件仅补必要构建约束，不手改机器码或 `EntryOff`、`TextSize`、`MaxStack`、`Pcsp`；包装与分发调整在目标模板、声明及集成代码中完成，模板变化后重新生成。每次重新生成都重做该接入检查。

**运行时分发**：在保留 x86 分支的前提下，为鲲鹏 Native 入口设置 NEON 默认实现；仅当该入口已生成并接入 SVE 产物，且运行环境支持其全部所需 CPU 特性时，切换为 SVE。没有 SVE 产物或不支持 SVE 时继续 NEON；只覆盖部分入口的 SVE 不影响其他入口。复用项目已有 CPU 检测，缺失时使用兼容目标 Go 版本的检测实现（如 `golang.org/x/sys/cpu` 的 `ARM64.HasSVE` 及所需附加特性），不能用编译宿主特性或目录名代替运行时检测。

JIT 在选路后才加载、注册相应变体，检查包 `init` 和初始化辅助函数不会提前加载或执行未选中的路径。静态模式链接已生成的变体，运行时选择函数入口，不引入动态加载，也不在初始化时执行未选路径的专属指令。不增加 NEON/SVE 均不可用时的通用回退方案。

## 5. 验证、失败处理与阶段 5 排错

阶段 4/5 将 C/C++ 委托范围、原生源码/模板或声明与生成物对应关系、原调用模式、源头命名样例、NEON/SVE 入口覆盖、Sonic/LLVM/Go/Loader 版本、完整生成参数、所需 CPU 特性、生成结果、运行分发、构建隔离和待验证项写入既有 `fix_history.txt` 与 `source_changes.txt`。原有手写 Plan9 的 `.s` 架构配对检查不用于判定 Native 生成链是否完整。

日志分别记明本次实际执行的 Native 源码改造、重生成或集成、涉及模块/文件/入口及结果，供阶段 6 条件输出“Native迁移优化仅支持鲲鹏平台运行。”。仅识别依赖、读取参考、获取或构建工具不算执行 Native 迁移；没有 SVE 实现时记录对应入口使用 NEON。生成失败及待验证状态如实保留，不作为完成证据。

| 情况 | 动作 |
|---|---|
| 独立 C/C++ 编译错误 | 按 §2 再委托；允许修改范围和快照重新核对 |
| ARM64 汇编、生成物、Loader 注册/静态绑定/ABI 错误 | 返回原生源码、生成参数、模板/声明或 Loader 版本定位根因，修复后按原模式重新生成；不直接编辑字节数组/栈元数据 |
| 无专属 SVE 实现，或运行 CPU 不支持该 SVE 产物所需特性 | 使用 NEON；前者不生成 SVE，后者不选择 SVE，不记为 NEON 迁移阻塞 |
| 工具失败、产物不全、必需源码缺失或 JIT Loader 不兼容 | 标记未完成/阻塞及所需条件，由 Go 主编排处理；不自动切换纯 Go、CGO、标量或互换 JIT/SL；已尝试的 SVE 生成失败不能改记成“没有 SVE 实现” |
| 普通 CGO 或手写 Plan9 问题 | 使用原速查表、案例和验证方法 |

阶段 5 先按上述归属分流，再应用原有通用排错流程。对 Native 路径按项目命令检查双架构构建与文件选择，并在可用鲲鹏目标机执行相关功能/差分、边界输入和 amd64 回归；检查实际选中的 Native/SIMD 路径、Loader 注册或静态绑定、ABI 与栈元数据。覆盖仅 NEON、NEON＋SVE、部分入口有 SVE、CPU 不支持 SVE、生成失败及未选路径初始化场景；在具备相应特性的环境执行该变体，不在不支持的 CPU 上强制执行 SVE。核对新增代码遵循源头命名与组织方式。性能关键路径按原阶段 5 要求执行基准测试。交叉编译成功不代表 Native 运行或性能已验证。

缺少目标机或未执行的检查明确记为“待验证”；工具/专项检查失败未解决时不能宣称迁移完成。
