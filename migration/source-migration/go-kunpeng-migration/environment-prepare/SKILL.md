---
name: environment-prepare
description: 当需要在迁移 Go 项目前只读检查目标机的 CPU 架构、指令集特性、Go/Clang/DevKit 工具链及磁盘空间时使用本 Skill（即使只问当前机器能否编译或跑通 ARM64 Go 项目也应触发）。不适用于安装系统软件、修改环境变量或改动项目源码。
license: MulanPSL-2.0
compatibility: 需要 Linux 环境与 Python 3.9+，在目标 ARM64 主机上运行以采集真实 CPU 特性与工具链信息。
metadata:
  author: Kunpeng DevKit
---

# 阶段 1：环境检测与准备

本阶段通过单一只读脚本完成环境探测，严禁在用户确认前自动执行工具安装或 `sudo` 覆盖系统工具。

## 执行命令

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 1 --event start
python3 -B "$SKILL_DIR/scripts/preflight_scan.py" \
  --project-root "$PROJECT_ROOT" \
  --work-dir "$WORK_DIR" \
  --output "$WORK_DIR/reports/preflight.json" \
  --stage-reports 1 \
  --summary
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 1 --event end
```

脚本优先读取 `/opt/kunpeng-migration/manifest.json`，并采集：
- 目标机架构、CPU 型号、`/proc/cpuinfo` `Features`（`asimd`/`sve`/`sve2`/`crc32`/`aes`/`pmull`/`atomics`/`asimddp`/`i8mm`）与目标机 SVE 向量长度 `sve_vl_bytes` / `sve_vl_bits`（优先实时 `prctl(PR_SVE_GET_VL)`，回退 `/proc/sys/abi/sve_default_vector_length`）；
- 已安装的全部 Go 版本（含满足 `plan9-cfg` 的 `Go >= 1.23`）、支持 `--go-frame` 的定制 LLVM19 Clang、`asm2arm_tool` 与 `link.ld`、`git`、`file`、CMake、`g++`/`clang++`、`make`/`ninja`、GCC/交叉编译器、系统 Clang、`objdump`/`readelf`、DevKit CLI、`benchstat`、`qemu-x86_64`、`bazel`/`blade`，以及 OpenJDK（版本下限取自 Ghidra 包内 `application.properties`）、Ghidra `analyzeHeadless` 与其原生反编译器能否在本机架构执行、天秤 `tiancheng` 与同级 `cpp-kunpeng-migration` Skill；
- 工作分区剩余磁盘空间（建议 ≥ 源码体积 × 5 且 ≥ 1 GB）及项目主构建系统（`go_mod`/`bazel`/`make`/`blade`）。

## 产物

| 文件 | 内容 |
| :--- | :--- |
| `reports/preflight.json` | 机器可读全量结果，阶段 2 与 `state_manager.py confirm` 直接复用 |
| `reports/environment_check_report.md` | 五张表：环境基础信息、Go 工具链、编译依赖状态、指令集能力、构建系统判定 |
| `reports/stage_1_pending_items.md` | 环境类待确认项（`env_` 前缀 YAML 块），无项时写「无待确认项」 |

## 执行边界

- 只读：不试编译、不运行探针、不安装工具、不修改 `PROJECT_ROOT` 与 `SOURCE_ROOT`。
- 不向用户提问：全部冲突项写入 `stage_1_pending_items.md`，在阶段 3 统一提问。
- 缺失或版本不一致（Go 低于 `go.mod` 要求、存在可迁移 `.s` 缺 `Go >= 1.23` 提取器工具链、缺定制 LLVM19 `--go-frame` / `asm2arm_tool` / `link.ld`、未采集到机器 `SVE VL`、缺目标架构 C 编译器、缺 `git` 或 `file`、主构建系统工具缺失、含 CGO/独立 C 缺 `devkit`、存在可迁移 `.s` 缺可用的 JDK + Ghidra 反编译链路或天秤、含独立 C/C++ 缺同级 `cpp-kunpeng-migration` Skill、磁盘不足）：
  由脚本汇总进 `stage_1_pending_items.md`；阶段 3 获得授权后参考 [tool-registry.md](references/tool-registry.md)、[download-verification.md](references/download-verification.md)、[build-tools-reference.md](references/build-tools-reference.md)、[ghidra-jdk-install.md](references/ghidra-jdk-install.md)、[internal-tools-install.md](references/internal-tools-install.md)、[devkit-download.md](references/devkit-download.md)、[native-loader-migration.md](../source-migration-scan/references/native-loader-migration.md) 或 [offline-dependencies.md](references/offline-dependencies.md) 完成安装登记，再重跑预检。
- 重跑预检只刷新 `preflight.json` 与阶段 1 产物：`preflight_scan.py --project-root … --work-dir … --output "$WORK_DIR/reports/preflight.json" --stage-reports 1 --summary`。严禁用 `--stage-reports all`，它会覆盖阶段 2 的切换清单、依赖报告与模型追加的待确认项。
- 脚本已自动覆盖主机架构、Go 工具链（含 `go_cpg >= 1.23` 与 `go.mod` 版本）、`asm2arm_tool` 工具链、机器 `SVE VL`、C 编译器、DevKit、构建系统工具、`git`/`file`、JDK + Ghidra、天秤、同级 C/C++ Skill、磁盘共十三类待确认项，并在报告提示 `manifest.json` 失效路径与 `/opt/kunpeng-migration` 写权限。
