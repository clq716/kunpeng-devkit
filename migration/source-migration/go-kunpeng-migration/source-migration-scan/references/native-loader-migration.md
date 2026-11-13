# 独立 C/C++ 委托与 Sonic Native 适配

仅在发现独立 C/C++ 源码或 Native 生成物（Loader JIT、工具生成的静态链接汇编）时读取。本文补充阶段 2、4、5 的来源分流，不改变六阶段编排、Go 文件内 CGO 处理或手写 Plan9 汇编迁移方法。

**强制约束（所有阶段及委托子任务）**：Sonic Native 代码仅识别是否存在及原 JIT/静态链接（SL）路径，用于 `asm2arm_tool` 参数选择；任何阶段，包括排错，都不得分析生成的 Native 代码具体逻辑、反汇编机器码或推导/修补栈元数据。所有 Native 代码生成及重新生成必须且只能通过 `asm2arm_tool`。以下输入准备、接口接入与黑盒验证均不授权分析生成物逻辑或手工生成 Native 代码。

普通 Plan 9 模板库、通用 WORD 编码器及模型直接改写均不适用于本路线，包括本工具生成的静态 `.s`。阶段 3 中 Native 的工具准备与模式告知独立记录，普通 Plan 9 的 SVE 编码规则仅用于其自身候选。后续准备选项可按真实统一委托自行选择，问题、选项、选择、证据及 `agent_auto` 来源写入现有决策日志，不追加确认。Loader 不兼容时，在项目原有 Go 版本和授权范围内查找兼容实现。仍无法解决时记录受影响入口和恢复条件，按[无人值守规则](../../SKILL.md#35-无人值守执行)继续独立工作。

## 1. 来源识别与阶段 2 记录

先根据路径、已有生成配置和非生成的绑定声明识别来源，覆盖实际选用的依赖模块、vendor 和 replace。阶段 2 不打开 Native 实现或生成物来确认来源，也不因 `.s` 后缀就归入手写汇编。

**阶段 2 停止条件**：确认 Sonic Native 存在后，转换/生成直接移交阶段 4 的 `asm2arm_tool`，只保留存在性、模式、配置/路径证据和 LLVM/Clang 准备信息，随即停止该项实现分析并排除出通用内容扫描。模式仅由已有配置/非生成绑定声明确定；不足则填“未知”，不追查生成包装、机器码、汇编、C/C++ 实现、Loader 内部或 ABI。疑似来源也记录缺口，不扩大阅读范围。后续输入准备归阶段 4，未明确 JIT/SL 模式前不得生成；阶段 2 不验证工具能否完成转换。

| 来源 | 判断依据 | 后续迁移归属（阶段 2 仅记录） |
|---|---|---|
| 独立 C/C++ | 独立 `.c` / `.cc` / `.cpp` / `.cxx` 及关联头文件、构建目标 | 阶段 4 按本文 §2 委托 C/C++ Skill，包括 Native 生成链中的源文件 |
| Native JIT | 生成配置、机器码字节数组文件的存在性、Loader 注册声明 | 阶段 4 按本文 §2 准备输入，再按 §3～§4 通过 `asm2arm_tool` 以 JIT 模式生成并接回 Loader |
| Native 静态链接 | 生成配置、工具生成的 Plan9 汇编文件的存在性及 Go 声明/静态绑定 | 阶段 4 按本文 §2 准备输入，再按 §3～§4 通过 `asm2arm_tool` 以 SL 模式生成，保留静态调用 |
| Go 文件内 CGO | `import "C"` 前的 C 代码、Go 绑定和 `#cgo` 指令 | 阶段 4/5 原有 CGO 适配与验证流程 |
| 手写 Plan9 | 手写 `TEXT ... (SB)` 等及对应 Go 声明 | 阶段 4/5 原有 Plan9 适配与验证流程 |

先仅枚举配置文件路径，再对明确的生成配置或非生成绑定声明作定向查询。以下 `STAGE2_NATIVE_CONFIG_FILES` 为按路径和已有来源记录筛选的 Bash 文件数组，每项是具体文件绝对路径，不含目录、通配符或生成物；只摘取模式/绑定声明，不展开实现函数体。配置不足就记录未知，不退回对项目的无边界内容搜索。已有证据足够判定后立即停止查询，不逐个机器码文件重复识别：

```bash
rg --files --hidden -g '!.git' -g 'go.mod' -g 'go.work' -g 'Makefile' -g '*.mk' -g '*.sh' -g '*.tmpl' "$PROJECT_ROOT"
if ((${#STAGE2_NATIVE_CONFIG_FILES[@]})); then
    rg -n 'sonic/loader|WrapGoC|loader\.Load|loader\.CFunc|asm2arm|asm2asm|go:generate|go:linkname|--mode|--goproto' -- "${STAGE2_NATIVE_CONFIG_FILES[@]}"
fi
```

对已解析出的实际依赖目录复用上述路径/配置识别方法。Loader 可以把机器码放进 `.go` 字节数组：即使没有 `import "C"` 或 `.s`，也不能按普通纯 Go 静态规则省略记录，但不读取数组内容。免检清单不替代存在性与模式记录；同一项记录后不再重复分析，计划切换的依赖仅在阶段 3 切换后根据新配置复核这两项。

在既有依赖分析报告中记录 Sonic Native 存在性及模式 `JIT / SL / 混合 / 未知`，混合模式按已有配置分别标记。存在时不对其运行环境进行整体验证，仅依据安装信息和版本命令判断 LLVM 是否需要下载、已有 LLVM/Clang 版本及是否来自 §3 指定的定制工具链；不运行 Native/Loader 测试，不验证 Go runtime/ABI、运行能力或 SVE 实现。记录工具归属、停止分析状态及准备结论，需用户决策的未知项写入原有待确认项，由阶段 3 告知工具准备情况及“未进行 Native 运行环境整体验证”。独立 C/C++ 仍列出允许委托修改的文件与构建目标。此阶段不迁移、不下载或构建工具、不生成代码；可复用阶段 1 对当前执行机器的只读 CPU 特性记录；阶段 4 生成前复核当前机器，阶段 2 不运行任何探针。

按生成来源区分静态 Native 与手写 Plan9，不能仅凭 `.s` 后缀、`TEXT` 或 `go:linkname` 判定归属。CGO 的静态库链接仍属原 CGO 流程，不是这里的 SL 模式。

## 2. 限域委托 cpp-kunpeng-migration

> 前置条件：本委托依赖同目录下安装的 `cpp-kunpeng-migration` skill（`$SKILL_ROOT/../cpp-kunpeng-migration/SKILL.md`，其中 `$SKILL_ROOT` 为本 go-kunpeng-migration skill 的根目录）。**该 skill 未安装时本节整段不可执行**：阶段 4 须将"存在独立 C/C++ 待迁移项"记为阻塞项（写入 fix_history.txt，注明"需先安装 cpp-kunpeng-migration skill 后重启本阶段"），禁止在无该 skill 的情况下由 agent 自行替代执行 C/C++ 扫描适配。

已安装时：读取 [C/C++ Skill 主入口](../../../cpp-kunpeng-migration/SKILL.md)（若相对链接失效按上述前置条件路径定位），以子 agent 执行**Go 阶段 4/5 内的 C/C++ 扫描适配子任务**。不重启 C/C++ 的完整六阶段流程。

委托前 Go 主流程已完成本轮扫描并取得报告。传入以下上下文，路径使用绝对路径：

| 输入 | 约束 |
|---|---|
| 源码目录、允许修改的文件/目标 | 只包括独立 C/C++、关联头文件和必要 Native 构建配置；不包含 Go 内嵌 CGO、手写 Plan9、Native 生成物 |
| 目标环境与依赖结论 | CPU/OS/工具链、现有扫描证据、阶段 3 直接决定或统一委托及其约束、决策记录路径 |
| 源头代码风格 | 提供待迁移模块目录、同类架构实现与命名样例；新增文件、函数、类型和变量沿用其组织、大小写及前后缀，不重命名无关既有接口 |
| C/C++ Skill 根目录 | 子任务 `SKILL_DIR` 指向 `cpp-kunpeng-migration`，不能沿用 Go 的同名变量 |
| 子任务工作目录与源码副本 | 传入 [原项目只读与补丁交付规则](../../references/migration-workspace.md)。所有读写目标按实际路径核对，写操作限父 `WORK_DIR` 下的专用副本，父流程路径保持原绑定 |
| 加速约束 | 仅对 Native 生成链：保留原 JIT/静态接口和 NEON 路径；当前 CPU 支持 SVE 时，准备配套 SVE 输入供 `asm2arm_tool` 额外生成并接入 SVE 路线；不分析生成物逻辑、不手工生成 Native、不允许禁用或标量降级 |

1. 在 Go 父 `WORK_DIR` 下创建唯一的 C/C++ 委托任务目录，完整复制本次委托的源码根目录，保留隐藏文件、符号链接、权限和构建上下文。保存委托开始时的不可变源码快照及文件清单。子任务仅修改副本中的允许范围，检查符号链接与构建依赖不会将写入导向原项目、原版快照或外部依赖。依赖位于另一个源码根时单独委托并记录目标路径，不直接写共享模块缓存。
2. 复用父流程已有环境/依赖结论与用户决策，只运行 C/C++ 扫描适配子流程。对同一已确认的 C/C++ 项显式映射 `SIMD_STRATEGY` → `AVX_STRATEGY`（`neon` / `ksl` / `disable`），不将 Go 内嵌 CGO 的策略自动套给别的源文件；Native 不能接受 `disable`。子任务沿用 Go 的无人值守规则，委托内未逐项决定的选项自行选择并登记，不向用户提问。回传原问题、选项、选择、理由与实际验证结果，保留 `agent_auto` 及委托依据；真正越界或缺资源的操作回传未完成项。
3. 使用独立报告、日志和决策文件；不得覆盖 Go 的报告或阶段状态。保存限域任务的路径、输入和进度以便恢复，不伪造独立六阶段全部完成。全项目构建验证和总结仍由 Go 主流程承担。
4. 回传**相对委托开始时快照**的源码补丁、修改文件/目标、扫描报告、策略、必要链接参数及未解决项。不能直接用仓库 HEAD 的 diff 充当委托补丁，否则会混入用户已有修改；排除构建产物、二进制和报告。
5. Go 主编排核对路径白名单及当前文件与快照的基线关系，先检查补丁可应用性，再将补丁应用到 Go 新版副本或工作目录内的可写依赖副本。基线变化或冲突先处理。依赖源码采用可写副本和依赖替换流程接入构建。
6. 将子任务目录、文件归属、补丁、未解决项及后续生成要求写入既有 `fix_history.txt` / `source_changes.txt`，并按决策 ID 将自动选择合并入父流程的 `user_decisions.txt`。阶段 5 的独立 C/C++ 错误按该记录再次委托。

## 3. 远程获取工具与独立构建

**阶段门控**：本节获取、构建与功能核实仅在阶段 4 或阶段 5 按来源返回修复时执行。阶段 2 只读取工具链版本/来源要求并查询已有安装信息，不执行本节命令，也不通过最小 C/Go/汇编样例、`go-frame` 编译探针或临时链接验证功能；无法确认时记录“待阶段 4 准备/阶段 5 验证”。读取本参考不代表可以提前执行后续阶段。

阶段 4/5 直接复用已核对的工具。缺失工具时，按阶段 3 直接决定或统一委托自动选择并记录下列获取和构建方案，不因缺少逐项工具确认而停止。确实缺少权限、来源或输入时记入既有报告，并继续处理其他入口或变体。

工具来自 [BoostKit sonic 的 asm2arm_tool](https://gitcode.com/boostkit/sonic/tree/f5427d00284373ef9cc2930e7579143f67e4eadb/tools/asm2arm_tool)，从 `https://gitcode.com/boostkit/sonic.git` 按固定提交 `f5427d00284373ef9cc2930e7579143f67e4eadb` 获取到 `$WORK_DIR/downloads/`，不跟随浮动分支。Skill 只保留获取和调用说明，不携带工具源码、校验清单或构建产物。保留下载仓库中的上游 README、Apache-2.0 LICENSE 和源码声明，不修改上游工具。

工具输入是 **ARM64 汇编**，不会把 x86 指令或 C/C++ 算法自动迁移到 ARM。Clang 仅用于准备该工具的中间输入，不能作为 Native 产物的替代生成流程；最终 Native 机器码、静态汇编及元数据均由 `asm2arm_tool` 生成。上游 README 包含完整 Sonic 仓库的构建/测试说明；本流程使用以下独立构建和参数化调用，不直接运行上游批量生成脚本。该脚本有固定目录假设，并同时生成 JIT/SL 多种模式，不能直接套用目标项目。

构建需 CMake ≥ 3.16、支持 C++17 的编译器及 LLVM19 的 clang/lld 开发库。普通发行版 LLVM19 不等同于支持 `go-frame` 的定制版本。使用 [kitex-contrib/llvm-project](https://github.com/kitex-contrib/llvm-project/tree/b1facfe9bd0e0d7fe78648807e835c1ed56487a0) 的 `hw_dev` 来源提交 `b1facfe9bd0e0d7fe78648807e835c1ed56487a0`；阶段 2 仅登记已有安装的版本、来源证据及未知项，能否复用留到阶段 4 工具准备和实际生成时核实。缺少依赖时报告准备项，不能在阶段 2 试编译补证据，也不能改用普通 Clang 绕过 ABI 要求。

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

涉及独立 C/C++ 时先完成 §2 的限域源码迁移；Sonic Native 仅按已识别的模式准备工具输入与接入配置，不分析生成代码的算法、指令或数据布局。按入口保留原调用模式：JIT 继续走 Loader，静态 Native 继续静态链接，不擅自互换。以源文件及变体为单位记录完整生成命令和工具版本；保留 amd64 原实现与构建入口。

对 Native 保留原 JIT/静态调用机制和配套优化编译参数，不新增 CGO 调用、不替换为纯 Go/标量实现、不禁用热路径。仅依据生成配置、工具结果及黑盒测试验证，不通过分析生成代码逻辑判断等价性或性能；实际吞吐量仍需目标机基准测试，本文不承诺跨 CPU 的数值性能相同。

**NEON 保底，CPU 支持时增加 SVE**：迁移的每个入口都要提供 NEON 路径。阶段 4 生成前通过当前执行环境的 CPU 特性信息判断 SVE 支持；支持时必须增加 SVE 生成轮，使用配套 SVE 输入并为 `asm2arm_tool` 添加 `--features=+sve`，后续集成、分发和验证同时保留 NEON、SVE 两条路线。不支持或无法确认时仅生成 NEON 并记录原因；支持但缺少配套输入或工具生成失败时记录未完成/阻塞，不得改记为无需 SVE 或手工补写。SVE 向量长度由官方工具及配套生成配置处理，沿用其必要参数（包括适用的 `--vl`），Skill 不增加独立的向量长度探测、匹配或控制逻辑。

**沿用源头风格**：新增包、目录、文件、函数、方法、类型和变量参照待迁移模块及相邻同类实现，保持组织、命名、大小写、前后缀与接口风格一致。源头按 `avx`、`sse` 分包时，在同层级新增 `neon`、按需新增 `sve`，例如 `avx.Decode`、`sse.Decode` 对应 `neon.Decode`、`sve.Decode`；源头在同包内区分架构时沿用其文件和符号约定，不强行拆包。通过源码、模板、`--package` 和输出目录对齐命名，同时保持工具要求的入口、固定生成后缀及 ABI 绑定；不为统一风格改写转换器。

### 4.2 编译 ARM64 汇编

使用同一定制 Clang 准备 `asm2arm_tool` 的中间输入。按原生成链保留优化等级（上游采用 `-O3`）、Go ABI 保留寄存器和栈约束；不要降到 `-O0` / `-O1`。以下是 NEON C 源码的命令骨架，先设置源文件、独立中间输出目录及项目真实 include/宏参数；所有占位参数来自阶段 4 的配套生成配置和 C/C++ 委托结果，不要求阶段 2 额外分析，也不复制 Sonic 的私有目录。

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

当前 CPU 支持 SVE 时，按配套 SVE 源码/宏配置另行准备工具输入，按所需特性调整 `-march`，移除上述 NEON 示例的 `-mllvm=--enable-shrink-wrap=0`，并沿用官方 SVE 生成参数 `-mllvm -disable-constant-hoisting -fno-addrsig -no-integrated-as`；`-D__SVE__` 和 AES 按配套生成配置设置，启用 AES 时运行分发也须检查该特性。不能仅给 NEON 输入增加 SVE 编译参数或改名就宣称生成了 SVE 路线，缺少配套输入时记录阻塞。跨环境生成须配置目标 sysroot/include，不能链接宿主库。C++ 源码使用对应语言前端，核对导出声明与调用约定；有 C++ runtime、外部函数/重定位依赖时依据工具文档及诊断处理，不能改为 CGO 兜底或分析生成物逻辑。

输入 `.s` 的文件 stem 必须与入口导出声明一致，例如 `skip_one.s` 对应 `skip_one`；不能只给输入文件追加 `_neon` / `_sve` 而不匹配声明。两变体使用各自的中间目录，按源头组织方式隔离同名入口或沿用已有符号区分方式，避免覆盖和冲突。调用前仅核对生成配置中的导出名、模板/Go 声明与 Loader/静态绑定，不分析汇编指令或生成代码逻辑；C++ 须明确名字修饰和 C ABI 导出。工具按 stem 查找入口，配置不匹配时停止生成并修正输入配置。

### 4.3 按原模式生成与接入

使用目标项目的模板/Go 声明、类型和包名；Sonic 自带模板可能引用其 `internal` 包，不能复制给其他模块。[官方两种机制说明](https://www.hikunpeng.com/developer/techArticles/20260529-4?envFlag=1) 区分了动态 Wrapper 和静态 Linkname；按原入口机制选择工具模式，不因为工具同时支持两种模式就互换。

| 原调用模式 | 参数化输入 | `input.s` 的预期生成物 | 接入要求 |
|---|---|---|---|
| JIT | `--mode JIT --tmpl <目标模板>` | `input.go`、`input_subr.go`、`input_text_arm64.go` | 保留 Loader/WrapGoC 注册和调用 |
| 静态 Native | `--mode SL --goproto <目标 Go 函数声明文件>` | `input_subr_arm64.go`、`input_arm64.s` | 保留配套 Go 声明、原静态绑定和调用；声明文件是输入，不是工具自动生成的第三个产物 |

JIT 须确认实际解析到的 Loader 支持 ARM64 和当前 Go runtime/ABI：BoostKit Sonic 的 loader 是单独模块，父模块替换不会自动继承依赖中的 `replace`，须核对消费项目实际采用的 loader 版本/替换路径。JIT 模板必须有独占一行、精确匹配的 `package {{PACKAGE}}`；工具仅替换该行并复制其后内容，不展开其他占位符，且丢弃此前所有行。固定的 `package foo` 会导致空产物。接入时恢复目标要求的版权声明和构建标签，并核对函数及 Loader 绑定名。

静态模式须准备与 Native 入口、签名和 ABI 对应的目标 Go 声明文件，保留原有包装和静态绑定，不将生成的 Plan9 汇编转入手写汇编流程。NEON/SVE 的调用接口一致，按源头的包或符号规则区分实现。

每个入口、变体和原调用模式使用本轮独立、空的输出目录，避免覆盖或把旧产物当成生成成功。以下变量由已核对的生成链设置；每次只运行对应的模式分支。示例先初始化本轮基础特性参数，配套配置的附加特性与 `--vl` 必须在变体 `case` 之后、调用工具之前补齐，不能丢弃：

```bash
# NATIVE_OUTPUT：本轮空输出目录；NATIVE_PACKAGE：沿用源头风格的目标包名
# NATIVE_MODE：该入口原模式 JIT 或 SL；NATIVE_TEMPLATE / NATIVE_GOPROTO：该模式对应的目标输入
# NATIVE_VARIANT：neon；当前 CPU 支持 SVE 时另增 sve 生成轮，各用配套输入和独立输出目录
# NATIVE_FEATURE_ARGS：NEON 默认为 ()；SVE 必须包含 --features=+sve，其他特性及 --vl 沿用配套配置
# 若配套配置需要 AES，SVE 特性参数使用 --features=+sve,+aes
case "$NATIVE_VARIANT" in
  neon) NATIVE_FEATURE_ARGS=() ;;
  sve) NATIVE_FEATURE_ARGS=(--features=+sve) ;;
  *) echo "未知 Native 生成路线，停止生成" >&2; exit 1 ;;
esac
# 在此按该入口的实际配套配置追加所需特性和 --vl，保留配置的参数单位。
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

仅检查该模式的全部预期产物非空、Go 文件语法可解析及接口声明是否匹配；SL 的符号绑定通过阶段 5 的构建和链接结果验证，不分析生成汇编或机器码具体逻辑。仅退出码为 0 或打印 `ALL DONE` 不够：上游部分模板/元数据写出失败不会传到最终退出码。缺少文件、模板未展开或元数据文件缺失时保留日志并停止接入，不能用另一变体生成成功掩盖失败。

JIT 的 `input.go`、`input_subr.go` 没有 arm64 文件名后缀，生成标签也不足以隔离架构。两种模式均须沿用目标已有隔离，并按需补齐生成文件和配套声明的 `arm64` 与原有 OS/`!noasm`/`!appengine` 等约束的交集，保持新旧构建标签一致；**普通目录名包含 arm64 或命名为 neon/sve 不代表 Go 自动隔离该包**，仍须检查导入选择与文件约束。对工具生成的机器码和元数据文件仅补必要构建约束，不手改机器码或 `EntryOff`、`TextSize`、`MaxStack`、`Pcsp`；包装与分发调整在目标模板、声明及集成代码中完成，模板变化后重新生成。每次重新生成都重做该接入检查。

**运行时分发**：在保留 x86 分支的前提下，为鲲鹏 Native 入口设置 NEON 默认实现；仅当该入口已生成并接入 SVE 产物，且运行环境支持其全部所需 CPU 特性时，切换为 SVE。没有 SVE 产物或不支持 SVE 时继续 NEON；只覆盖部分入口的 SVE 不影响其他入口。复用项目已有 CPU 检测，缺失时使用兼容目标 Go 版本的检测实现（如 `golang.org/x/sys/cpu` 的 `ARM64.HasSVE` 及所需附加特性），不能用编译宿主特性或目录名代替运行时检测。

JIT 在选路后才加载、注册相应变体；仅依据目标模板、非生成的集成代码及黑盒结果，确认初始化不会提前加载或执行未选中的路径，不分析工具生成的包装函数逻辑。静态模式链接已生成的变体，运行时选择函数入口，不引入动态加载，也不在初始化时执行未选路径的专属指令。不增加 NEON/SVE 均不可用时的通用回退方案。

## 5. 验证、失败处理与阶段 5 排错

阶段 4/5 将 C/C++ 委托范围、原生源码/模板或声明与生成物对应关系、原调用模式、源头命名样例、NEON/SVE 入口覆盖、Sonic/LLVM/Go/Loader 版本、完整生成参数、所需 CPU 特性、生成结果、运行分发、构建隔离和待验证项写入既有 `fix_history.txt` 与 `source_changes.txt`。原有手写 Plan9 的 `.s` 架构配对检查不用于判定 Native 生成链是否完整。

日志分别记明本次实际执行的 Native 源码改造、重生成或集成、涉及模块/文件/入口及结果，供阶段 6 条件输出“Native迁移优化仅支持鲲鹏平台运行。”。仅识别依赖、读取参考、获取或构建工具不算执行 Native 迁移；记录当前 CPU 的 SVE 判断依据、工具参数及 NEON/SVE 两条路线的生成与接入结果。生成失败及待验证状态如实保留，不作为完成证据。

| 情况 | 动作 |
|---|---|
| 独立 C/C++ 编译错误 | 按 §2 再委托；允许修改范围和快照重新核对 |
| ARM64 汇编、生成物、Loader 注册/静态绑定/ABI 错误 | 仅依据工具/构建日志检查输入配置、生成参数、模板/声明及 Loader 版本；修正后仅通过 `asm2arm_tool` 按原模式重新生成，不分析生成逻辑或编辑字节数组/栈元数据 |
| 生成时当前 CPU 不支持 SVE，或运行 CPU 不支持该 SVE 产物所需特性 | 前者仅生成 NEON 并记录；后者运行时选择 NEON，保留已生成的 NEON/SVE 双路线，不记为 NEON 迁移阻塞 |
| 工具失败、产物不全、必需源码缺失或 JIT Loader 不兼容 | 标记未完成/阻塞及所需条件，由 Go 主编排处理；不自动切换纯 Go、CGO、标量或互换 JIT/SL；当前 CPU 支持 SVE 但缺少输入或生成失败不能改记成“无需 SVE” |
| 普通 CGO 或手写 Plan9 问题 | 使用原速查表、案例和验证方法 |

阶段 5 先按上述归属分流，再应用原有通用排错流程。对 Native 路径仅按项目命令检查双架构构建与文件选择，并在鲲鹏目标机原生执行 arm64 功能/差分与边界输入等黑盒测试；不新增 x86 运行用例；依据接入配置、日志和测试结果确认实际选择的路线，不分析生成代码具体逻辑、ABI 实现或栈元数据。当前 CPU 支持 SVE 时，后续必须同时保留并验证 NEON 和 SVE 两条路线；覆盖仅 NEON、NEON＋SVE、运行 CPU 不支持 SVE、生成失败及未选路径初始化场景，不在不支持的 CPU 上强制执行 SVE。核对新增接入代码遵循源头命名与组织方式。性能关键路径按原阶段 5 要求执行基准测试。交叉编译成功不代表 Native 运行或性能已验证。

缺少目标机或未执行的检查明确记为“待验证”；工具/专项检查失败未解决时不能宣称迁移完成。
