# 独立 C/C++ 子任务委托（`cpp-kunpeng-migration`）

> 适用范围：项目含独立 `.c`/`.cc`/`.cpp`/`.cxx` 源码（非 Go 文件内嵌 CGO），或 Native 生成链需要适配 C/C++ 源码时按需读取。

## 1. 前置条件

本委托依赖同级目录安装的 `cpp-kunpeng-migration` Skill（`$SKILL_DIR/../cpp-kunpeng-migration/SKILL.md`）。

阶段 1 预检会探测该 Skill 是否存在：项目含独立 C/C++ 文件且同级 Skill 缺失时，`preflight.json` 记入 `missing_cpp_skill` 并生成 `env_cpp_skill` 待确认项。阶段 1 不自动安装同级 Skill，由阶段 3 询问安装、不委托还是中止。

若该 Skill 未安装且用户未确认不委托，不得由 Agent 自行替代执行 C/C++ 扫描适配；阶段 4 必须将此项记为阻塞并向用户说明，安装后从阶段 4 继续。

## 2. 传入子任务的上下文（使用绝对路径）

| 输入 | 约束 |
|---|---|
| 允许修改范围 | 仅包含独立 C/C++、关联头文件和必要 Native 构建配置，不含 Go 内嵌 CGO、手写 Plan 9 与 Native 生成物 |
| 环境与决策 | 目标 CPU/OS/工具链、现有扫描结果及阶段 3 已确认的逐项策略 |
| 源头代码风格 | 指定待迁移模块目录与命名样例；新增文件、函数和类型沿用原有组织与命名 |
| 子任务 `SKILL_DIR` | 指向 `cpp-kunpeng-migration`，不能沿用 Go 的同名变量 |
| 子任务 `WORK_DIR` | 位于 `$WORK_DIR/cpp-tasks/<task_id>/`，`PROJECT_ROOT` 指向子任务工作副本 |
| Native 加速约束 | 仅对 Native 生成链：保留原 JIT/静态接口与 NEON 路径，支持 SVE 时准备配套 SVE 输入，禁止禁用或标量降级 |

## 3. 执行与合入规则

1. 在 `$WORK_DIR/cpp-tasks/` 下创建独立目录并复制委托范围，保留隐藏文件、权限和基线快照，所有修改只落在子任务工作副本中。
2. 复用父流程结论，只运行 C/C++ 扫描适配子流程；显式映射 `SIMD_STRATEGY` → `AVX_STRATEGY`（`neon` / `ksl` / `disable`），Native 源码禁止使用 `disable`。需新增决策时交回 Go 主流程提问。
3. 使用独立日志和状态文件，不得覆盖 Go 主流程的 `migration_state.json` 或报告；全项目构建与验收仍由 Go 主流程在阶段 5 执行。
4. 回传相对委托快照的源码补丁（严禁直接用仓库 HEAD diff 充当补丁）、修改文件清单和未解决项；排除构建产物与二进制。
5. Go 主流程核对路径白名单与基线后检查补丁可应用性并合入 `PROJECT_ROOT`，随即登记交接记录：

   ```bash
   python3 -B "$SKILL_DIR/scripts/state_manager.py" delegation \
     --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
     --purpose standalone_cpp|sonic_native_c_adapt \
     --task-dir "$WORK_DIR/cpp-tasks/<task_id>" --status applied \
     --applied-file <相对 PROJECT_ROOT 的落盘文件> [--patch <补丁文件>] \
     --note "<子任务目录与补丁来源>"
   ```

   `--status applied|verified` 至少给 1 个 `--applied-file`，路径须留在 `PROJECT_ROOT` 内、非软链接且已落盘为常规文件；`--patch` 存在时记录其 `patch_sha256`；按 `(purpose, task_dir)` 幂等更新。这条记录同时是阶段 5 工作区洁净检查的 `.c` 白名单与回流依据：`dep_standalone_cpp=delegate` 或 `dep_native_c_delegation=delegate` 时缺记录或文件未落盘，`state_manager.py gate` 直接拦截。
6. 阶段 5 出现独立 C/C++ 构建或运行错误时，按以上记录重新委托修复。

## 4. Native 生成链 C 源的输入契约

预检把含 x86 专属 intrinsics、头或内联汇编的 Sonic Native C 源记入 `cgo.sonic_native_c_adapt_files`，并生成阶段 3 待确认项 `dep_native_c_delegation`。委托这类源码时，子任务产物必须满足下列契约，合入项目后由 `asm2arm_build.py build` 校验：

- 入口函数签名与 `--go-sig` / `--goproto` 声明一致，参数与返回值只用 C 标量与指针；`asm2arm_build.py` 用 `_inspect_c_entry_ast` 与 `_validate_c_entry_ast` 校验。
- 按 freestanding 编译：`-nostdlib -fno-builtin -fno-jump-tables -fno-exceptions -fno-stack-protector -mno-red-zone -ffixed-x28 -ffixed-x9`，不得依赖 libc 符号或运行时初始化。
- 栈深由 `_validate_clang_asm` 限制，超限需显式 `--allow-large-stack` 并说明理由。
- 目标架构替代只用 NEON intrinsics 或等价标量实现；SVE 档位另需配套 SVE 源码（`arm_sve.h` 的 VLA 写法），不得用 `disable` 或标量降级顶替。
- 手写 SVE 实现必须遵守 [sve-idioms.md](plan9/sve-idioms.md) 第 3 节的「谓词转位掩码」「结果归因」「误编译判据」三条，委托时把该文件的绝对路径随上下文传给子任务：谓词→位掩码的权重选择用 `svsel`+`svmul`（**禁止用按位 AND**，`b∈{0,1}` 与 `2^k` 相与只保留权重 1）、`svwhilelt_*_u64(op1,op2)` 激活 lane `[0, op2-op1)` 而非 `[op1,op2)`、结果不符时先用标量参考核对期望值再归因工具链。
- 适配产物必须落回项目源码树；只存在于工作目录的补丁不进交付补丁，重新生成会退回未适配状态。
- 子任务不得改动 Go 侧 dispatch、已生成的产物与 `asm2arm` 工具链；`--mode` 与档位由 Go 主流程决定。
