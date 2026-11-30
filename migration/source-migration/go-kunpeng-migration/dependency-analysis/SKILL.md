---
name: dependency-analysis
description: Go 鲲鹏迁移前静态核对模块依赖、CGO、vendor 二进制、生成器与 build tags。不适用于执行编译、修改 go.mod 或迁移汇编。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# 阶段 2 前置：依赖与源码核对

直接读取 Phase 1 产出的 `$WORK_DIR/reports/preflight.json`，避免重复执行耗时的手工 Bash 遍历：

1. 读取免检清单：初始化并读取 `$WORK_DIR/kunpeng_confirmed.md`（不存在时从 `dependency-analysis/assets/kunpeng_confirmed_template.md` 复制）。命中清单的依赖记为待切换项，交 Phase 2 逐项确认后再切换。
2. 核对 `preflight.json` 关键风险项：
   - `build_system.go_mod`：检查私有模块、本地 `replace` 路径与无根多模块冲突（`multi_module_ambiguous`）；
   - `cgo` & `vendor_binaries`：识别需源码编译/替换的 x86 `.so`/`.a`、CGO x86 intrinsics 及独立 C/C++ 文件；
   - `generators`：只要存在可迁移 `.s`，且含 `avo` 生成源（包括 fork 或 `arm64` 生成代码）或 Sonic Native，就交由 Phase 2 请用户选定 `generator_route`（严禁纯 Go 回退）；
   - `plan9_asm`：汇总 `amd64` `.s` 文件数、总行数、粗 ISA 分布（SSE/AVX2/AVX512/CRC32/AES/LOCK）及缺失 `_arm64.s` 清单；
   - `build_tags`：登记 `not_arm64_files`、`bare_not_amd64_files` 及 `negative_fallback_files`（如 `noasmtest`/`purego`），供 Phase 3 负向标签互斥修复使用。
3. 汇总待确认项：将全部 `confirmation_blockers` 与依赖决策交主控在 Phase 2 一次性提问确认。
