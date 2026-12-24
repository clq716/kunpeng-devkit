---
name: dependency-analysis
description: 当需要在改动代码前静态盘点 Go 项目的模块依赖、CGO 风险、vendor 预编译二进制、汇编生成器与构建标签约束时使用本 Skill（即使只问项目里哪些包不支持 ARM64 也应触发）。不适用于实际编译构建、修改 go.mod 或编写汇编实现。
license: MulanPSL-2.0
compatibility: 需要 Python 3.9+ 与可读的本地 Go 工作副本。
metadata:
  author: Kunpeng DevKit
---

# 阶段 2：依赖分析与静态兼容性评估

直接复用阶段 1 产出的 `$WORK_DIR/reports/preflight.json`，不重复扫描项目。

## 执行命令

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 2 --event start
python3 -B "$SKILL_DIR/scripts/preflight_scan.py" \
  --project-root "$PROJECT_ROOT" \
  --work-dir "$WORK_DIR" \
  --from-json "$WORK_DIR/reports/preflight.json" \
  --stage-reports 2 \
  --confirmed "$WORK_DIR/kunpeng_confirmed.md" \
  --dep-analysis "$WORK_DIR/reports/stage_2_analysis.json"
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 2 --event end
```

## 产物

| 文件 | 内容 |
| :--- | :--- |
| `reports/dependency_analysis_<项目名>.md` | go.mod 依赖（含只读探测结论与纯 Go 回退性能优化提示）、CGO 与 x86 专属代码、Plan 9 汇编清单、vendor 预编译二进制、构建标签、汇编生成器、测试用例与 testdata、待用户手动确认清单八节 |
| `reports/stage_2_pending_items.md` | 依赖类待确认项（`dep_` 前缀 YAML 块，含 `dep_sonic_native_mode`、`dep_sonic_loader_switch` 与 `dep_amd64_only_modules`），无项时写「无待确认项」 |
| `reports/stage_2_switch_list.md` | 命中免检清单的待切换依赖，不生成待确认项 |

## 步骤

1. 免检清单：不存在 `$WORK_DIR/kunpeng_confirmed.md` 时先从 `assets/kunpeng_confirmed_template.md` 复制。
   加载顺序为任务级 `--confirmed` > 机器级（登记表 `confirmed_deps` 指向的文件，未登记时取 `/opt/kunpeng-migration/kunpeng_confirmed.md`）> Skill 内置基线 `assets/kunpeng_confirmed_builtin.md`（缺失则该层为空），按依赖名去重并标注来源层。
   命中清单的依赖只进待切换清单，切换动作在阶段 3 经用户逐项确认后执行。
2. 核对 `preflight.json` 关键风险项：
   - `build_system.go_mod` 与 `go_mods`：汇总各模块声明、私有模块、本地 `replace` 路径与无根多模块冲突（`multi_module_ambiguous`）；
   - `cgo` 与 `vendor_binaries`：需源码编译或替换的 x86 `.so`/`.a`、CGO x86 intrinsics 及独立 C/C++ 文件（已排除 Plan 9 上游 C 生成源 `upstream_c` 与 Sonic Native C 源码；其中含 x86 专属 intrinsics、头或内联汇编的记入 `sonic_native_c_adapt_files` 并生成 `dep_native_c_delegation`）；
   - `generators`：存在 Sonic Native 或（含可迁移 `.s` 且含 `avo` 生成源）时，交阶段 3 请用户选定 `generator_route`（严禁纯 Go 回退）；
   - Sonic Native 产物模式：`generators.sonic_native_mode` 按源架构证据给出 `original_mode`（`JIT`、`SL`、`mixed` 或 `unknown`）与证据文件，并生成 `dep_sonic_native_mode`，推荐值取原模式，另一种模式按例外列出；
   - `dependencies.third_party_probe`：`preflight_scan.py` 调 `scripts/go_dep_probe.py` 只读探测项目实际 import 的外部模块，按四档给结论：`arm64-blocked`（架构不匹配）、`arm64-pure-go-fallback`（静态未见架构障碍，arm64 为纯 Go 回退）、`arm64-supported`（静态未见架构障碍）、`unknown`（未知待验证）；本地找不到源码的模块标 `source-unavailable`（未知待验证）。只有 `arm64-blocked` 且未被 loader 切换项或免检清单接管的模块生成 `dep_amd64_only_modules`，`arm64-pure-go-fallback` 只在报告给性能优化提示、不阻塞阶段 3；
   - loader 类依赖：`generators.sonic_loader` 记录官方 sonic/loader 的 `gomod_path`、`locked_version`、`has_replace`/`replace_target`、配套仓库与子目录（`default_repo`/`default_subpath`，取自 `tool-sources.json`）与本机 `local_loader_dir`/`local_loader_ready`；`needs_switch_review` 为真时生成 `dep_sonic_loader_switch`（`remote_replace_or_require` 推荐、`local_replace_loader`、`keep_locked_verified`、`fallback_sl_exception`），远端固定版本优先于本机路径 `replace`。核对以配套仓库为准，本机模块缓存只作线索；存在目标架构实现时不得据上游已发布版本判定不可行，结论与证据进阶段 3 待确认项；
   - `plan9_asm`：汇总 `amd64` `.s` 文件数、行数、ISA 分布、纯 Go 回退/上游 C 线索与缺失 `_arm64.s` 清单；`sonic_native_asm_files` 只登记路径与大小，不读内容、不进通用汇编清单；按[平台查询登记条件](../source-migration-scan/references/plan9/plan9-source-disposition.md)逐个核对空探测及真实 ARM64 空实现，无法确认时保留待处理；
   - `build_tags`：登记 `not_arm64_files`、`bare_not_amd64_files` 与 `negative_fallback_files`，供阶段 4 负向标签互斥修复使用。
   - `tests`：`*_test.go` 用例数、按包核对 testdata 路径（含原始字符串和 `//go:embed`，排除普通注释）、缺失项、用户指定目录与联网测试文件；缺失项进待确认项 `dep_testdata_missing`，联网用例进 `dep_test_network`。
3. 逐模块静态结论：把每个外部模块的结论写入 `$WORK_DIR/reports/stage_2_analysis.json` 后重渲染报告。
   ```json
   {
     "modules": [
       {"name": "example.org/priv", "version": "v1.2.0", "verdict": "未知待验证",
        "evidence": "私有仓库，无本地源码", "priority": "P1"}
     ],
     "notes": ["本地 replace 指向的路径缺失，见待确认项"]
   }
   ```
   `verdict` 只写「静态未见架构障碍 / 存在候选实现 / 架构不匹配 / 未知待验证」并注明证据来源；未验证不得写成通过。未写 `stage_2_analysis.json` 的模块由探测结果自动填结论与证据（`arm64-blocked` 架构不匹配、`arm64-pure-go-fallback` 静态未见架构障碍（arm64 为纯 Go 回退）、`arm64-supported` 静态未见架构障碍、`unknown` 与 `source-unavailable` 未知待验证）。
   `verdict` 为「架构不匹配」的依赖必须继续查更新版本：列出模块代理可见的版本，逐版核对目标架构专属文件、构建标签与非目标架构回退分支，把候选版本、证据与影响面写入 `stage_2_pending_items.md`；本阶段只记录候选，严禁改 `go.mod`、下载依赖或试编译。
4. 补充待确认项：脚本已覆盖生成器路线、CGO 策略、多模块范围、x86 预编译二进制、缺失 replace、独立 C/C++、loader 切换、amd64 专属依赖、缺失 testdata、联网测试十类；模型可按同一 YAML 格式追加条目，id 不得与脚本生成项重名（重跑预检时脚本生成项会按当前结论消失，追加项会保留）。
5. 用户指定了 testdata 位置，或测试明确从 `runtime.GOROOT()` 拼接路径时，核对实际目录。后者必须用本次工具链的 `go env GOROOT` 逐段还原拼接，验证目标存在。
   用 `--testdata-dir <目录>`（可重复）重跑本阶段命令，只重算 `project.tests` 并写回 `preflight.json`。逐项比对 `resolved_from_provided` 与实际读取路径。相对路径从测试包解析。仅文件名相同不能替代原件，未解析项保留在 `dep_testdata_missing`。

## 执行边界

- 只读：不编译、不链接、不生成代码、不运行探针、不下载依赖、不安装工具、不修改 `PROJECT_ROOT` 与 `SOURCE_ROOT`。工具补齐属于阶段 1，依赖切换属于阶段 3。
- 第三方依赖探测只解析 `go.mod`、import 与已存在的本地源码目录（本地 `replace`、`vendor`、`GOMODCACHE`），不调用 `go get`、`go mod download`、`go list`、`go build`，不访问外网。
- 不向用户提问：全部待确认项写入 `stage_2_pending_items.md`，在阶段 3 统一提问。
- 证据不足即记「未知待验证」并写明缺失条件；存在待验证项不妨碍本阶段完成。
