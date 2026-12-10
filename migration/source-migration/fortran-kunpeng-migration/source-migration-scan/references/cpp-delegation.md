# 独立 C/C++ 子任务委托（`cpp-kunpeng-migration`）

适用范围：Fortran 工程包含独立 `.c`/`.cc`/`.cpp`/`.cxx`/`.h`/`.hpp` 或 `.vcxproj` 源码（含 Windows 头文件如 `io.h`/`winsock2.h`、`_countof`/`_cdecl`、`clock()` 跨平台差异或 x86 intrinsics）时读取。

## 1. 前置条件与边界

本委托依赖同级目录的 `cpp-kunpeng-migration` Skill（`$SKILL_DIR/../cpp-kunpeng-migration/SKILL.md`）。

- 阶段 1 由 `host_tool_discovery.py` 自动探测同级目录；若存在独立 C/C++ 源码但同级 Skill 缺失，记入 `env_cpp_skill` 待确认项交阶段 3 决策（安装、暂不委托或中止）。
- 同级 Skill 缺失且用户未确认跳过时，严禁由 Fortran 流程自行扫描改写独立 C/C++ 源码。
- 职责边界：C/C++ 源码本体与 C/C++ 运行库/头文件/宏差异归 `cpp-kunpeng-migration`；Fortran 侧 `BIND(C)`、`ISO_C_BINDING` 与接口声明契约归本 Skill。

## 2. 传入子任务的上下文

| 输入项 | 约束 |
| :--- | :--- |
| 路径白名单 | 仅限独立 C/C++ 源码、关联头文件与 C/C++ 子构建文件，不含 `.f`/`.f90` 源码 |
| 源平台上下文 | 明确传递阶段 3 锁定的 `source.os`（`windows` 或 `linux`）与源编译器（`icc`/`msvc` 等） |
| Fortran/C ABI 契约 | 传入由本 Skill 整理的符号命名（`BIND(C)`）、显式字符串长度与 LP64 整数宽窄约定 |
| 子任务目录 | 独立落于 `$WORK_DIR/cpp-tasks/<task_id>/`，不得覆盖主流程 `migration_state.json` |

## 3. 执行、登记与合入规则

1. 通过 `state_manager.py delegation --action plan --task-id <id> --sub-work-dir <dir> --source-os <os> --whitelist <files...>` 登记委托任务。
2. 子任务只运行 C/C++ 适配子流程，回传相对委托基线的补丁与未解决项（若源为 Windows 且下游未覆盖部分 Windows C/C++ 项，需显式记入未解决清单并回传）。
3. 主流程校验补丁严格命中白名单并合入 `PROJECT_ROOT`，依次执行 `delegation --action record` 与 `delegation --action verify`；全仓构建、测试与数值验收统一在阶段 5 执行。
