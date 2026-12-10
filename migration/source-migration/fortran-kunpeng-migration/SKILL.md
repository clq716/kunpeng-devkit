---
name: fortran-kunpeng-migration
description: 当用户需要把 Windows 或 Linux x86 上的 Fortran 源码项目迁到鲲鹏 ARM64 与 openEuler、解决 Intel 编译器方言（ifort/ifx）到 GNU Fortran 或毕昇编译器的兼容报错、处理固定格式截断与编码换行问题、替换 MKL/IFPORT 依赖、修复 Fortran/C 混编 ABI 差异，或排查跨平台浮点数值不一致时使用本 Skill（仅提及迁到 ARM 或适配欧拉也触发）。不适用于纯 C/C++、Go、Java、SQL 迁移、Docker 镜像制作，以及不涉及平台迁移的纯 Fortran 性能调优。
license: MulanPSL-2.0
compatibility: 需要 Linux/arm64（openEuler）目标环境或静态分析环境、Python 3.9+、git、gfortran 或毕昇 flang、C 编译器与 CMake/Make/fpm；涉及数学库与并行时可选 KML、OpenMPI/HMPI、ai-migration 与 iconv/dos2unix。
metadata:
  author: Kunpeng DevKit
---

# Fortran 源码鲲鹏（ARM64）迁移 Skill

## 基本原则

1. 原始源码只读，补丁交付：全程禁止修改 `SOURCE_ROOT`，全部改动只在 `WORK_DIR/source` 工作副本执行，收尾导出 `reports/migration.patch`（见 [migration-workspace.md](references/migration-workspace.md)）。
2. 三份画像锁定与串行推进：阶段 3 锁定源平台、目标工具链与验证等级三份画像后，阶段 4 起不得私自切换；阶段 4 由单 Agent 按模块依赖顺序串行修改，禁止派发子 Agent 并发改写源码。
3. 严禁掩盖静默错误与隐含语义契约：`!DEC$` 条件编译、固定格式 72 列越界、`RECL` 单位错位、数组拷贝与重分配差异、隐式零初始化、`REAL*10` 降精度与默认 FMA 收缩等静默隐患必须按域核对并源码修复，不得擅自用 `-std=legacy`、`-fallow-argument-mismatch`、`-finit-local-zero` 或 `-ffast-math` 掩盖。
4. 独立 C/C++ 走同级委托：独立 `.c`/`.cpp`/`.h` 源码委托同级 `cpp-kunpeng-migration` 隔离适配（见 [cpp-delegation.md](source-migration-scan/references/cpp-delegation.md)），本 Skill 只负责 Fortran 源码及 Fortran/C ABI 接缝契约，严禁越权自行改写独立 C/C++ 文件。
5. 单编译器族原则：目标工程及其依赖的 MPI、HDF5、NetCDF、FFTW `.mod` 与目标文件必须全部由同一编译器族构建，禁止混用不同编译器产出的 `.mod`。
6. 严格数值开关与分级诚实交付：L3 数值验收必须包含 `-ffp-contract=off` 并禁止 `-ffast-math`；验收按 L1 构建、L2 测试、L3 数值回归三级推进，报告必须写明实际等级，缺参考基线时严禁宣称“数值已验证”。
7. 按需读取与外部自测分离：参考文档仅在触发条件成立时加载，不在 Skill 目录内存放测试用例。

## 工作目录约定

任务根目录固定为 `/opt/kunpeng-migration/source_migration/fortran-kunpeng-migration/tasks`。初始化前先扫描 `$TASKS_ROOT/*/reports/migration_state.json`，若存在相同 `source_root` 且阶段 1–6 未闭合的任务，先询问用户续跑还是新建任务。

```bash
SKILL_DIR=<本 Skill 根目录绝对路径>
SOURCE_ROOT=<原始项目绝对路径>
TASKS_ROOT=/opt/kunpeng-migration/source_migration/fortran-kunpeng-migration/tasks
TASK_ID="$(basename "$SOURCE_ROOT")-$(date +%Y%m%d-%H%M%S)"
WORK_DIR="$TASKS_ROOT/$TASK_ID"
PROJECT_ROOT="$WORK_DIR/source"
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" init --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
python3 -B "$SKILL_DIR/scripts/state_manager.py" init --work-dir "$WORK_DIR" --source-root "$SOURCE_ROOT" --task-id "$TASK_ID"
mkdir -p "$WORK_DIR"/{downloads,build,logs,scan}
```

## 整体流程（6 阶段）

### 阶段 1：环境检测与准备（详见 [environment-prepare/SKILL.md](environment-prepare/SKILL.md)）

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 1 --event start
python3 -B "$SKILL_DIR/scripts/fortran_preflight.py" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --stage-reports 1
python3 -B "$SKILL_DIR/scripts/tool_installer.py" --work-dir "$WORK_DIR"
python3 -B "$SKILL_DIR/scripts/fortran_preflight.py" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --stage-reports 1
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 1 --event end
```

产出 `reports/preflight.json`、`reports/tool_install_report.json`、`reports/environment_check_report.md`、`reports/stage_1_pending_items.md`。若返回 `no_fortran_sources` 阻断，按 [exception-handling.md](references/exception-handling.md) 中止确认。本阶段严禁修改工作副本或试编译。

### 阶段 2：依赖分析与静态画像（详见 [dependency-analysis/SKILL.md](dependency-analysis/SKILL.md)）

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 2 --event start
python3 -B "$SKILL_DIR/scripts/fortran_preflight.py" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
  --from-json "$WORK_DIR/reports/preflight.json" --stage-reports 2 \
  --confirmed "$WORK_DIR/kunpeng_confirmed.md"
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 2 --event end
```

产出 `reports/dependency_analysis_<项目名>.md`、`reports/stage_2_pending_items.md`、`reports/stage_2_switch_list.md`。缺 `kunpeng_confirmed.md` 时先从 [kunpeng_confirmed_template.md](dependency-analysis/assets/kunpeng_confirmed_template.md) 复制。

### 阶段 3：汇总待确认项与画像锁定

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 3 --event start
```

1. 合并 `stage_1_pending_items.md` 与 `stage_2_pending_items.md`，用阻塞提问工具一次向用户确认目标编译器（`gfortran` 或 `bisheng_flang`）、数学库后端、Windows 批处理转码、`REAL*10` 精度策略与验收等级（L1/L2/L3），并逐条登记：
   ```bash
   python3 -B "$SKILL_DIR/scripts/state_manager.py" decision \
     --work-dir "$WORK_DIR" --id <item_id> --choice <option> --note "<说明>"
   ```
2. 若命中 `stage_2_switch_list.md`，先读 [kunpeng-confirmed-write.md](dependency-analysis/references/kunpeng-confirmed-write.md)，经用户逐项确认后执行 `state_manager.py switch`（`plan` → 切换 → `record` → `verify`）。
3. 锁定三份画像并闭合阶段 3：
   ```bash
   python3 -B "$SKILL_DIR/scripts/state_manager.py" confirm \
     --work-dir "$WORK_DIR" --preflight "$WORK_DIR/reports/preflight.json"
   python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 3 --event end
   ```

### 阶段 4：源码适配与分模块推进（详见 [source-migration-scan/SKILL.md](source-migration-scan/SKILL.md)）

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 4 --event start
```

1. Windows 来源且已获确认时，先运行 `encoding_eol_prep.py --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --apply` 消除 GBK/BOM/CRLF 与大小写路径错配。
2. 运行 `option_map.py` 映射构建选项（支持 `--sln`/`--vfproj --config Release --emit-cmake`），再运行 `fortran_scan.py`（目标机有编译器时加 `--use-compiler`，有 DevKit 报告时加 `--devkit-summary`）与 `fortran_module_graph.py` 产出 `findings.json`、`findings_brief.md`、`module_graph.json` 与 `abi_contract.json`，随后 `state_manager.py finding sync` 同步账本。
3. 单 Agent 循环运行 `state_manager.py next-batch --work-dir "$WORK_DIR" --max-parallel 1` 按自底向上 `.mod` 依赖层串行修复 `build_break` 与 `silent_wrong` 发现项，每层验证后提交工作副本 git 检查点；任何放宽开关必须登记 `state_manager.py waiver add`。
4. 完成后重跑 `fortran_scan.py` 确认 `build_break` 与未豁免 `silent_wrong` 清零，再闭合阶段 4。

### 阶段 5：全仓构建、测试与数值回归验收（详见 [sourcecode-build-verify/SKILL.md](sourcecode-build-verify/SKILL.md)）

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 5 --event start
python3 -B "$SKILL_DIR/scripts/build_receipt.py" build --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --cmd "<构建命令>" --require-arm64 --strict-fp
```

1. 按锁定等级执行 `build_receipt.py test` 与 `numeric_compare.py`；若 L3 数值超出容差，严格按 [numeric-triage-protocol.md](references/numeric-triage-protocol.md) 四步排查，不得盲目放宽容差。
2. 运行 `state_manager.py gate --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" --source-root "$SOURCE_ROOT"` 放行。

### 阶段 6：报告、补丁与交付（详见 [migration-summary/SKILL.md](migration-summary/SKILL.md)）

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" render --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT"
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" patch --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 6 --event end
python3 -B "$SKILL_DIR/scripts/state_manager.py" render --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT"
```

## 按需参考加载表（禁止启动时预读）

| 触发场景 | 仅此时读取对应文档 |
| :--- | :--- |
| 缺源码路径、非鲲鹏主机、无 Fortran 编译器或脚本报错 | [exception-handling.md](references/exception-handling.md) |
| 了解隔离副本排除目录、续跑与补丁校验细则 | [migration-workspace.md](references/migration-workspace.md) |
| 阶段 1 自动装不上工具、需手动登记或配置毕昇编译器 | [tool-registry.md](environment-prepare/references/tool-registry.md)、[compiler-setup.md](environment-prepare/references/compiler-setup.md) |
| 处理外部科学计算库单编译器族重编或维护免检清单 | [single-compiler-family.md](dependency-analysis/references/single-compiler-family.md)、[kunpeng-confirmed-write.md](dependency-analysis/references/kunpeng-confirmed-write.md) |
| 改写 `!DEC$`、72 列截断、逻辑运算符、`STRUCTURE`/`RECORD` 或格式串宽度 | [dialect-and-format.md](source-migration-scan/references/dialect-and-format.md) |
| 核对 `RECL` 单位、数组拷贝/`POINTER`/`realloc_lhs`、零初始化与 `.TRUE.` 位表示 | [implicit-semantics.md](source-migration-scan/references/implicit-semantics.md) |
| 处理 Windows 工程、IFPORT/IFWIN、非标准 `OPEN` 说明符与路径 | [windows-to-linux.md](source-migration-scan/references/windows-to-linux.md) |
| 替换 MKL BLAS/LAPACK/ScaLAPACK/DFTI/PARDISO 或 MPI | [mkl-to-kml.md](source-migration-scan/references/mkl-to-kml.md) |
| 项目含独立 C/C++ 源码需委托同级 Skill，或修复 Fortran/C 混编 ABI | [cpp-delegation.md](source-migration-scan/references/cpp-delegation.md)、[fortran-c-abi.md](source-migration-scan/references/fortran-c-abi.md) |
| 遇到阶段 5 编译链接报错、未初始化异常或数值偏差 | [build-error-quickfix.md](sourcecode-build-verify/references/build-error-quickfix.md)、[numeric-triage-protocol.md](references/numeric-triage-protocol.md) |
| 需对已知形状数组做变量级浮点精度追踪 | [precision-analyzer.md](sourcecode-build-verify/references/precision-analyzer.md) |
