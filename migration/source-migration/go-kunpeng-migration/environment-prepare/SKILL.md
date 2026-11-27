---
name: environment-prepare
description: Go 鲲鹏迁移的环境检测子 Skill（v7）。依托 scripts/preflight_scan.py 执行只读环境与硬件能力探测（Go/Clang/DevKit/benchstat/HWCAP/SVE-VL/磁盘）。不擅自安装或修改系统工具。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# 阶段 1：确定性环境检测（v7）

本阶段通过单一只读脚本完成环境探测，**严禁在用户确认前自动执行 `env_provision.sh --install` 或 `sudo` 覆盖系统工具**。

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

若存在缺失必需工具（如 `go` 版本低于 `go.mod` 要求、高性能内核轨缺少 `clang`、CGO 轨缺少 `devkit`/`gcc`、Blade `< 3.0` 或磁盘不足），**全部汇总到 Phase 2 一次性向用户提问确认**；获得用户授权后再执行按需安装（参考 [build-tools-reference.md](references/build-tools-reference.md) 或 `scripts/env_provision.sh --install`）。
