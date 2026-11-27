---
name: dependency-analysis
description: Go 鲲鹏迁移的静态依赖与源码画像分析子 Skill（v7）。基于 preflight_scan.py 输出与 kunpeng_confirmed.md 免检清单汇总依赖冲突、CGO、vendor 二进制、生成器与 build tags，不执行编译或代码修改。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# 阶段 2 前置：依赖与源码画像核对（v7）

本步骤直接消费 Phase 1 产出的 `$WORK_DIR/reports/preflight.json`，避免重复执行耗时的手工 Bash 遍历：

1. **读取免检清单**：初始化并读取 `$WORK_DIR/kunpeng_confirmed.md`（不存在时从 `dependency-analysis/assets/kunpeng_confirmed_template.md` 复制）。命中清单的依赖记为待切换项，交 Phase 2 逐项确认后再切换。
2. **核对 `preflight.json` 关键风险项**：
   - `build_system.go_mod`：检查私有模块或本地 `replace` 路径；
   - `cgo` & `vendor_binaries`：识别需源码编译/替换的 x86 `.so`/`.a` 以及 CGO x86 intrinsics；
   - `generators`：识别 `avo` 生成源（已静态标注是否含 `arm64` 关键词）及 Sonic Native，留交 Phase 2 确认路线；
   - `plan9_asm`：汇总 `amd64` `.s` 文件数、总行数、粗 ISA 分布（SSE/AVX2/AVX512/CRC32/AES/LOCK）及缺失 `_arm64.s` 清单；
   - `build_tags`：登记 `not_arm64_files`、`bare_not_amd64_files` 及 `negative_fallback_files`（如 `noasmtest`/`purego`），供 Phase 3 负向标签互斥修复使用。
3. **汇总待确认项**：将全部需用户决策的依赖冲突、工具安装项与轨道分流建议（`lightweight` / `generator` / `perf-kernel`）交主控在 Phase 2 一次性提问确认。
