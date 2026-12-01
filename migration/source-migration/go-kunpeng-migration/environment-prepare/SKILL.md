---
name: environment-prepare
description: 当需要在迁移 Go 项目前只读检查目标机的 CPU 架构、指令集特性、Go/Clang/DevKit 工具链及磁盘空间时使用本 Skill（即使只问当前机器能否编译或跑通 ARM64 Go 项目也应触发）。不适用于安装系统软件、修改环境变量或改动项目源码。
license: MulanPSL-2.0
compatibility: 需要 Linux 环境与 Python 3.9+，在目标 ARM64 主机上运行以采集真实 CPU 特性与工具链信息。
metadata:
  author: Kunpeng DevKit
---

# 阶段 1：环境检测

本阶段通过单一只读脚本完成环境探测，严禁在用户确认前自动执行工具安装或 `sudo` 覆盖系统工具。

## 执行命令

```bash
python3 -B "$SKILL_DIR/scripts/preflight_scan.py" \
  --project-root "$PROJECT_ROOT" \
  --work-dir "$WORK_DIR" \
  --output "$WORK_DIR/reports/preflight.json" \
  --summary
```

脚本优先读取 `/opt/kunpeng-migration/manifest.json`，并采集：
- 目标机架构、CPU 型号、`/proc/cpuinfo` `Features`（`asimd`/`sve`/`sve2`/`crc32`/`aes`/`pmull`/`atomics`/`asimddp`/`i8mm`）与 `sve_default_vector_length`；
- 已安装的全部 Go 版本、Clang（优先 LLVM-19）、`objdump`/`readelf`、DevKit CLI、`benchstat`、`qemu-x86_64`；
- 工作分区剩余磁盘空间（建议 ≥ 源码体积 × 5 且 ≥ 1 GB）及项目主构建系统（`go_mod`/`bazel`/`make`/`blade`）。

## 缺失或版本不一致处置

若存在缺失必需工具（如 `go` 版本低于 `go.mod` 要求、存在可迁移 `.s` 但缺少 `clang`、含 CGO/C/C++ 缺少 `devkit`/`gcc`、Blade `< 3.0` 或磁盘不足）：
- 全部汇总到 阶段 2 一次性向用户提问确认。
- 获得用户授权后再参考 [build-tools-reference.md](references/build-tools-reference.md) 或 [offline-dependencies.md](../references/offline-dependencies.md) 执行按需安装。
