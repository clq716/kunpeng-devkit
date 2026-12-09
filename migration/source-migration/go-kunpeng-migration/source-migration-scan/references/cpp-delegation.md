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
5. Go 主流程核对路径白名单与基线后检查补丁可应用性并合入 `PROJECT_ROOT`，通过 `state_manager.py entry` 备注记录子任务目录与补丁来源。
6. 阶段 5 出现独立 C/C++ 构建或运行错误时，按以上记录重新委托修复。
