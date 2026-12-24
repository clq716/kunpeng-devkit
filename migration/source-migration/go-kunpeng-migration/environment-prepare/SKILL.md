---
name: environment-prepare
description: 当需要在迁移 Go 项目前检查目标机的 CPU 架构、指令集特性、Go/Clang/AI Migration Tool 工具链及磁盘空间，并自动补齐缺失或版本不符的构建工具时使用本 Skill（即使只问当前机器能否编译或跑通 ARM64 Go 项目也应触发）。不适用于改动项目源码与构建配置、切换项目依赖，或做依赖的静态兼容性盘点。
license: MulanPSL-2.0
compatibility: 需要 Linux 环境与 Python 3.9+，在目标 ARM64 主机上运行以采集真实 CPU 特性与工具链信息；自动安装需要网络或预下载资产，写 /opt/kunpeng-migration 与系统目录需要相应权限。
metadata:
  author: Kunpeng DevKit
---

# 阶段 1：环境检测与准备

本阶段按「探测 → 自动修复安装 → 复检」执行：探测由只读的 `preflight_scan.py` 完成，安装由 `tool_installer.py` 完成。阶段 1 不向用户提问，装不上的项写入待确认项，由阶段 3 统一提问。

检测是全量的（`host.tools` 记录所有工具的实况），判定与安装按本次涉及的迁移路线裁剪：预检把涉及路线写进 `preflight.json` 的 `project.routing.involved_routes`，`tool_installer.py` 只安装 baseline 工具与这些路线需要的工具。路线到工具的映射见 [route-tools.json](assets/route-tools.json)。

CGO 路线与工具计划共用 `project.cgo.files`。仅在目标构建条件下确认不生效的文件保留在 `project.cgo.build_inactive_files`，不计入路线。仅有 `ignore` 生成文件时不得列出 CGO 路线。另有生效的 `linux && cgo` 文件时必须列出并只统计生效项。判定失败的候选仍按需处理 CGO。

## 执行命令

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 1 --event start
python3 -B "$SKILL_DIR/scripts/preflight_scan.py" \
  --project-root "$PROJECT_ROOT" \
  --work-dir "$WORK_DIR" \
  --output "$WORK_DIR/reports/preflight.json" \
  --stage-reports 1 --summary
python3 -B "$SKILL_DIR/scripts/tool_installer.py" --work-dir "$WORK_DIR"
python3 -B "$SKILL_DIR/scripts/preflight_scan.py" \
  --project-root "$PROJECT_ROOT" \
  --work-dir "$WORK_DIR" \
  --output "$WORK_DIR/reports/preflight.json" \
  --stage-reports 1 --summary
# 复检后按项目实际的 Go 版本与 CGO 复扫，再记录 phase 1 end
PROJECT_GO="$(python3 -B -c 'import json,sys; print(json.load(open(sys.argv[1]))["host"]["tools"]["project_go"] or "")' "$WORK_DIR/reports/preflight.json")"
if [ -n "$PROJECT_GO" ]; then
  VERSION="$(cd "$PROJECT_ROOT" && GOTOOLCHAIN=local "$PROJECT_GO" env GOVERSION)" || exit 1
  CGO="$(cd "$PROJECT_ROOT" && GOTOOLCHAIN=local "$PROJECT_GO" env CGO_ENABLED)" || exit 1
  ASM_CONTEXT=(--go-version "$VERSION" --amd64-level 1)
  case "$CGO" in 1) ASM_CONTEXT+=(--cgo) ;; 0) ;; *) exit 1 ;; esac
  python3 -B "$SKILL_DIR/scripts/preflight_scan.py" --project-root "$PROJECT_ROOT" \
    --work-dir "$WORK_DIR" --output "$WORK_DIR/reports/preflight.json" \
    --stage-reports 1 --summary "${ASM_CONTEXT[@]}" || exit 1
fi
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 1 --event end
```

复检后取 `host.tools.project_go` 作为 `PROJECT_GO`：它是按[查找顺序](references/tool-registry.md)第一个满足 `go.mod` 中 `go` 行的 Go，不一定是 `PATH` 里的那个；都不满足时为第一个 Go，并报 `missing_go_version`。在项目目录读实际版本和 CGO，按实际配置调整 `ASM_CONTEXT` 的 `--tags`、`--amd64-level` 与 `--cgo`；无法确定时保留待确认项。后续各阶段的 `--go` 一律使用项目 Go。预检返回 `no_go_sources` 阻断时，按主 `SKILL.md` 的[异常处理](../references/exception-handling.md)中止确认。预检输出环境 ISA、工具链（含同级 `compat_go`）、`build_tags`、静态分类与基准清单。

探测采集分四类：

- 主机与指令集：架构、CPU 型号、`/proc/cpuinfo` 的 `Features`（`asimd`/`sve`/`sve2`/`crc32`/`aes`/`pmull`/`atomics`/`asimddp`/`i8mm`），以及 SVE 向量长度 `sve_vl_bytes` / `sve_vl_bits`（优先实时 `prctl(PR_SVE_GET_VL)`，回退 `/proc/sys/abi/sve_default_vector_length`）。
- Go 与编译工具链：已安装的全部 Go 版本（含满足 `plan9-cfg` 的 `Go >= 1.23`）、系统 Clang、`objdump`/`llvm-objdump`、`readelf`、GCC 与交叉编译器、`g++`/`clang++`；另采集 Go 模块代理原始值（`GOPROXY`/`GOSUMDB`/`GOMODCACHE` 等），按 3 秒超时做只读 HEAD 探针写入 `host.go_module_env`（离线加 `--no-network-probe`）。
- 构建与迁移工具：`git`、`file`、CMake、`make`/`ninja`、`bazel`/`blade`、`benchstat`、AI Migration Tool（`ai-migration`）、`asm2arm_tool`（Sonic Native 可选）与同级 `cpp-kunpeng-migration` Skill。
- 容量与构建系统：工作分区剩余磁盘空间（建议 ≥ 源码体积 × 5 且 ≥ 1 GB）、项目主构建系统。

## 自动修复范围

`tool_installer.py` 按 `preflight.json` 的 `project.routing.confirmation_blockers` 生成修复计划，逐项执行「下载 → 架构与校验和核对 → 安装 → 跑真实命令验证 → 登记 `manifest.json`」。下载源、版本与真实资产名来自 [tool-sources.json](assets/tool-sources.json)，链接按内部定制版 > 国内镜像 > 官方选取。安装后统一初始化共享 Go 模块缓存 `/opt/kunpeng-migration/cache/gomodcache`（`--cache-root` 可覆盖；无权限或只读父目录时记录 `shared_gomodcache.status=fallback` 并回退 `$WORK_DIR/build/gomodcache`，不阻断退出码）。

| 缺失项 | 自动动作 | 落点 |
| :--- | :--- | :--- |
| `missing_go` / `missing_go_version` / `missing_go_cpg` | 下载 Go tarball，版本取 `go.mod` 中 `go` 与 `toolchain` 行的较高者，不低于清单默认版本 | `/opt/kunpeng-migration/tools/go<版本>/`，登记 `go_cpg` |
| `missing_clang_toolchain` | 包管理器安装 `clang` 与 `binutils` | 系统路径，登记 `clang` / `objdump` |
| `missing_c_compiler` | arm 主机装 `gcc`，x86 交叉装 `gcc-aarch64-linux-gnu` | 系统路径 |
| `missing_ai_migration`（仅 `ai_migration_required == true`） | 下载 `DevKit-AI-Migration-Tool-<版本>-Linux-Kunpeng.tar.gz` | `/opt/kunpeng-migration/tools/ai-migration/`，登记 `ai_migration` |
| `missing_git` / `missing_file` | 包管理器安装 | 系统路径 |
| `missing_build_tool` | bazel 下载二进制并建 `/usr/local/bin/bazel` 链接；blade 源码 `pip3 install`；make 走包管理器 | `/opt/kunpeng-migration/tools/<工具>/` |
| `benchstat`（加 `--with-optional`） | `go install golang.org/x/perf/cmd/benchstat@<钉死 commit>` | `/opt/kunpeng-migration/tools/benchstat/`，登记 `benchstat` |

按路线裁剪的边界：baseline（Go、`git`、`file`、C 编译器、主构建系统工具）永不裁剪；Plan 9 工具（`go_cpg`、`clang`、`objdump`）的判定条件是「存在可迁移 amd64 `.s`」，不随 track 变化，因为 `generator` 路线下同仓手写 `.s` 仍走三库 + `c2plan9.py`。`--routes <路线 id>` 可只按指定路线规划。

不自动处理、保持待确认项：`missing_asm2arm_toolchain`、`missing_sve_vl`、`non_arm64_host`、`missing_cpp_skill`、`multi_module_ambiguous`、磁盘不足、`cgo_strategy_needed`、`generator_route_choice`、`missing_offline_gomodcache`。

常用开关：`--dry-run` 只出计划；`--offline --offline-dir <目录>` 只用预下载资产；`--only go,ai_migration` 限定工具；`--no-sudo` 禁用提权（系统包与 `/usr/local` 链接改由用户手动完成）。脚本非交互，退出码 `0` 全部就绪、`1` 存在失败项、`2` 输入不可用。

## 产物

| 文件 | 内容 |
| :--- | :--- |
| `reports/preflight.json` | 机器可读全量结果，阶段 2 与 `state_manager.py confirm` 直接复用 |
| `reports/tool_install_report.json` | 每个工具的安装方式、路径、版本、登记结果与失败原因 |
| `reports/environment_check_report.md` | 五张表加「本次涉及的迁移路线」表与「阶段 1 自动安装记录」表；无关工具标注「本路线不需要」 |
| `reports/stage_1_pending_items.md` | 自动装不上的环境类待确认项（`env_` 前缀 YAML 块），无项时写「无待确认项」 |

## 执行边界

- 只读范围：`PROJECT_ROOT` 与 `SOURCE_ROOT` 全程不修改；不试编译、不运行项目探针。
- 允许系统级改动：安装工具、写 `/opt/kunpeng-migration/tools`、用 `sudo` 装系统包或建 `/usr/local/bin` 链接。写权限不足时脚本直接失败并说明，不静默降级。
- 不向用户提问：全部冲突项写入 `stage_1_pending_items.md`，在阶段 3 统一提问。
- 安装失败不无限重试：单个下载按 `--retries` 重试，失败原因写进 `tool_install_report.json`，对应待确认项的选项收敛为重试、提供路径或中止。
- 磁盘不足只写待确认项，严禁删除项目或系统文件腾空间。
- 阶段 3 的 `generator_route` / `cgo_strategy` 决策改变路线后，必须重跑 `tool_installer.py` 与预检，补齐新路线需要的工具。
- 复检只刷新阶段 1 产物：重跑 `preflight_scan.py … --stage-reports 1 --summary`。不要用 `--stage-reports all`，原因见主 `SKILL.md` 阶段 3 第 3 步。
- 自动安装仍装不上的项，按 [tool-registry.md](references/tool-registry.md)、[download-verification.md](references/download-verification.md)、[build-tools-reference.md](references/build-tools-reference.md)、[ai-migration-download.md](references/ai-migration-download.md) 手动处理；弱网或离线环境先读 [offline-dependencies.md](references/offline-dependencies.md)；Sonic Native 专有链见 [native-loader-migration.md](../source-migration-scan/references/native-loader-migration.md)。
