# 分类 04：第三方 amd64 专属 Go 依赖探测与分层免检清单执行方案

> 已归档，仅供追查历史。状态和替代文档见[归档索引](../../README.md)。

适用对象为接手实施的编码 Agent。问题背景见 [多路线协同与隔离现状问题分析-20261223.md](../多路线协同与隔离现状问题分析-20261223.md) 第六章，总排程与公共红线见 [README.md](README.md)。本方案解决 `base64x` 类第三方依赖在阶段 2 无法自动区分「编译阻断」与「ARM64 静默回退纯 Go」的问题，并将免检清单升级为可跨任务复用的三层加载与精确模块名匹配。

## 前置条件与执行红线

1. 合入顺序：
   - **Step 1（新增独立模块 `scripts/go_dep_probe.py` 与其单元测试）与既有脚本完全解耦，可立即并行开发**（只需 `script_common.resolve_gomodcache` 已在 `2d596d95` 中存在）；
   - **Step 2–4（接入 `preflight_scan.py`、`tool_registry.py` 与文档）** 须在 [03-SonicLoader默认非官方配套与子模块切换执行方案.md](03-SonicLoader默认非官方配套与子模块切换执行方案.md) 合入后执行。
2. 允许修改或新增的正式文件清单（严格限定）：
   - `migration/source-migration/go-kunpeng-migration/scripts/go_dep_probe.py`（新增）
   - `migration/source-migration/go-kunpeng-migration/scripts/tool_registry.py`
   - `migration/source-migration/go-kunpeng-migration/scripts/preflight_scan.py`
   - `migration/source-migration/go-kunpeng-migration/dependency-analysis/assets/kunpeng_confirmed_template.md`
   - `migration/source-migration/go-kunpeng-migration/dependency-analysis/SKILL.md`
   - `migration/source-migration/go-kunpeng-migration/dependency-analysis/references/kunpeng-confirmed-write.md`
   - `migration/source-migration/go-kunpeng-migration/environment-prepare/references/tool-registry.md`
3. 严禁触碰的范围：
   - 阶段 2 严守只读边界：`go_dep_probe.py` **严禁**调用 `go get`、`go mod download`、`go list`（可能触发写 `go.mod`/下载模块）、`go build` 或任何网络请求，只允许纯文件只读扫描本地 `replace`、`vendor/` 与已有 `GOMODCACHE`；
   - 严禁修改 `scripts/plan9-analysis/`、`assets/plan9-analysis/`、`scripts/state_manager.py`、`scripts/asm2arm_build.py`；
   - 严禁在 `go_dep_probe.py` 或 `preflight_scan.py` 中硬编码具体第三方开源仓库名（如 `base64x`）做特判，所有判定必须基于 Go 构建标签、文件名架构后缀与 `.s`/`.go` 覆盖关系。
4. 验收策略约定（已拍板）：
   - `arm64-blocked`（编译阻断）且未命中免检清单 → 自动生成阶段 2 待确认项 `dep_amd64_only_modules`；
   - `arm64-pure-go-fallback`（编译通过但 ARM64 退化纯 Go，无 `.s` 加速）→ 写入 `preflight.json` 与阶段 2 报告单列「纯 Go 回退性能优化提示」，**不阻塞**阶段 3 `confirm`。

## Step 0：基线核对

```bash
git rev-parse --short HEAD
git status --short
python3 -B -m pytest \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_preflight_stage2.py \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_tool_registry.py \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_evals/test_skill_eval_suite.py \
  -q
```

## Step 1：编写纯标准库只读模块 `scripts/go_dep_probe.py`（可立即并行）

新建 `migration/source-migration/go-kunpeng-migration/scripts/go_dep_probe.py`（Python 3.9+ 纯标准库，支持 `--help` 与 JSON 输出，模块 docstring 不含 `\bv[5-9]` 或 `\bz0?[1-9]`）。

### 1.1 CLI 接口

```bash
python3 -B scripts/go_dep_probe.py \
  --project-root <PROJECT_ROOT> \
  [--work-dir <WORK_DIR>] \
  [--gomodcache <目录>] \
  [--go-bin <go路径，仅用于只读查询 go env GOMODCACHE>] \
  [--output <JSON路径>]
```

退出码：0 成功，2 参数或项目路径无效。

### 1.2 核心只读判定算法（5 步防误报设计）

1. **收集项目实际 import 路径（`collect_project_imports(project_root) -> Set[str]`）**：
   - 遍历项目所有非测试生产 `.go` 文件（跳过 `.git`、`vendor`、`testdata`、`node_modules` 及以 `.` 或 `_` 开头的目录/文件）；
   - 剥离 `//` 与 `/* ... */` 注释后解析 `import "..."` 与 `import (...)` 块中的双引号字符串，过滤标准库（首段不含 `.` 的路径）与项目自身模块前缀，得到外部包导入集合 `imported_pkgs`。
2. **解析全仓 `go.mod` 的 `require` 与 `replace`（`collect_gomod_deps(project_root)`）**：
   - 支持根目录与子目录 `go.mod`；解析每条 `require <module> <version>`（区分直接依赖与 `// indirect`）以及 `replace <old> [oldver] => <new> [newver]`。
   - 把 `imported_pkgs` 按最长前缀匹配归属到对应的 `require` 模块，得到每个模块实际被项目引用的子包相对路径列表 `used_subpkgs`（如项目引用了 `example.com/lib/sub`，则 `used_subpkgs = ["sub"]`；项目直接引用模块根则含 `"."`）。
   - **关键防误报原则**：如果外部模块里只有未被项目 import 的 `cmd/` 或 `tools/` 包含 `amd64` 专属代码，绝不能据此把整个模块误报为 `arm64-blocked`。
3. **只读定位外部模块本地源码目录（`locate_module_source(...)`）**：
   - 对每个 `require` 模块（有 `replace` 时使用替换目标），严格按以下优先级查找已存在的本地只读目录，**绝不创建目录或触发下载**：
     1. `go.mod` 中指向本地路径的 `replace`（相对 `go.mod` 所在目录或绝对路径）；
     2. 项目内 `vendor/<module_path>`；
     3. 已提供的 `--gomodcache` 或通过 `script_common.resolve_gomodcache` 定位的共享/任务缓存目录，按 Go 官方 module cache 大小写转义规则（每个大写 ASCII 字母 `X` 编码为 `!x`）拼出 `<cache>/<escaped_mod>@<version>`；
     4. 宿主机原有只读缓存（仅当上述均未命中时，通过 `go env GOMODCACHE` 带 `GOTOOLCHAIN=local` 与 10 秒超时只读读取路径，或查 `~/go/pkg/mod`）。
   - 若所有路径均不存在，记录 `source_dir = None`、`source_origin = "none"`，模块直接判为 `"status": "source-unavailable"`。
4. **纯 Python 构建约束求值器（`eval_file_active(filename, header_text, target_os, target_arch) -> Optional[bool]`）**：
   - 第一步：检查 Go 标准的 `_GOOS` / `_GOARCH` 文件名后缀规则（例如 `foo_amd64.go` / `foo_amd64.s` 仅匹配 `amd64`，`foo_arm64.go` 仅匹配 `arm64`，`foo_windows.go` / `foo_darwin.go` 对 `linux` 返回 `False`）。
   - 第二步：提取头部 `//go:build`（优先，Go 1.17+ 权威）或旧式 `// +build` 约束行：
     - 递归下降解析 `||`、`&&`、`!` 与括号；
     - 已知标签集合：针对 `(linux, amd64)` 设 `{"linux", "unix", "amd64", "gc"}` 为真，其他已知 OS/Arch（`darwin`, `windows`, `freebsd`, `arm64`, `386`, `arm`, `ppc64le`, `riscv64`, `s390x`, `wasm`, `loong64`）与常见负向标签（`noasm`, `purego`, `nounsafe`, `noasmtest`, `ignore`）为假；针对 `(linux, arm64)` 将 `arm64` 置真、`amd64` 置假；`go1.x` 标签按合理默认或项目 Go 版本求值；
     - 遇到未知自定义标签（如业务自定义特性标签）时，采用三值逻辑（`True` / `False` / `None` 未知），例如 `unknown && amd64` 对 `arm64` 仍可确定为 `False`，`unknown || arm64` 对 `arm64` 仍可确定为 `True`，无法确定则返回 `None`（绝不把未知静默当作 `True` 或 `False`）。
5. **单包与模块级四档聚合（`probe_module_packages(...)`）**：
   - 确定该模块待检子包集合：优先取 `used_subpkgs`；对每个 `used_subpkg`，做 1 跳到 3 跳的同模块内部 import 追踪（上限 32 个子包，防止巨型仓遍历超时），以捕获「顶层包跨平台、但内部 `internal/native` 或 `internal/asm` 子包仅支持 amd64」的典型形态（例如 `base64x` 顶层包引用 `internal/native/avx2`）。若无法确定 `used_subpkgs`（如间接依赖且未直接 import），仅扫描模块根目录（若根无 `.go` 文件则记为 `unknown`）。
   - 对每个待检子包统计非测试 `.go` 与 `.s` 在 `(linux, amd64)` 与 `(linux, arm64)` 下的生效数（`amd64_go`、`arm64_go`、`amd64_s`、`arm64_s`、`unknown_files`）：
     - **`arm64-blocked`**：`arm64_go == 0` 且 `unknown_files == 0` 且（`amd64_go > 0` 或存在因 `!arm64`/`amd64` 排除的 `.go` 文件）；
     - **`arm64-pure-go-fallback`**：`arm64_go > 0`、`arm64_s == 0` 且 `amd64_s > 0`（说明该包在 amd64 有汇编加速，但 arm64 仅有纯 Go 回退）；
     - **`arm64-supported`**：`arm64_go > 0` 且（`arm64_s > 0` 或 `amd64_s == 0`）；
     - **`unknown`**：存在未判定约束导致无法归入前三档。
   - 模块级聚合规则：
     - 任一实际使用子包为 `arm64-blocked` → 模块为 `"arm64-blocked"`；
     - 否则若任一实际使用子包（含其同模块内部被 `amd64` 引用的子包）为 `arm64-pure-go-fallback` → 模块为 `"arm64-pure-go-fallback"`；
     - 否则若存在 `unknown` 子包 → `"unknown"`；
     - 否则 → `"arm64-supported"`。

### 1.3 返回 JSON Schema

```json
{
  "schema_version": 1,
  "checked_modules": 12,
  "counts": {
    "arm64-blocked": 1,
    "arm64-pure-go-fallback": 2,
    "arm64-supported": 7,
    "source-unavailable": 2,
    "unknown": 0
  },
  "modules": [
    {
      "module": "example.org/codec",
      "version": "v0.1.2",
      "gomod_path": "go.mod",
      "direct": true,
      "status": "arm64-pure-go-fallback",
      "source_origin": "gomodcache",
      "used_subpkgs": ["."],
      "blocked_packages": [],
      "fallback_packages": ["."],
      "amd64_asm_files": ["internal/asm/fast_amd64.s"],
      "evidence": "linux/amd64 生效 1 个 .s 汇编文件，linux/arm64 仅生效纯 Go 实现（无 arm64 .s）"
    }
  ]
}
```

## Step 2：将 `go_dep_probe.py` 接入 `preflight_scan.py`

目标文件：`migration/source-migration/go-kunpeng-migration/scripts/preflight_scan.py`（须在分类 03 合入后执行）。

1. 在 `scan_project()` 中调用 `go_dep_probe.probe_project_dependencies(project_root, work_dir=work_dir, go_bin=...)`（仅当存在 `go.mod` `requires` 时运行；异常时降级为空结果并记录错误摘要，绝不中断预检），将结果写入 `project["dependencies"] = {"third_party_probe": probe_result}`。
2. 保持阶段 2 `--from-json` 严格只读复用：不重新运行探针，直接读取 `preflight.json` 中已落盘的 `project.dependencies.third_party_probe`。
3. 更新 `_dep_gomod_rows`（当前约 L2830-L2860）：
   - 优先级保持为：`stage_2_analysis.json` 显式结论 > `third_party_probe` 自动结论 > 兜底 `未知待验证`；
   - 自动映射规则：
     - `arm64-blocked` → `verdict = "架构不匹配"`, `priority = "P0"`；
     - `arm64-pure-go-fallback` → `verdict = "静态未见架构障碍（arm64 为纯 Go 回退）"`, `priority = "P2"`；
     - `arm64-supported` → `verdict = "静态未见架构障碍"`, `priority = "-"`；
     - `source-unavailable` / `unknown` → `verdict = "未知待验证"`, `priority = "P1"`。
4. 在 `render_dep_report` 第一节 `go.mod 依赖` 末尾：当存在 `arm64-pure-go-fallback` 模块时，附加一段「纯 Go 回退性能优化提示」（列出模块名、版本与 amd64 汇编文件数，说明编译无障碍但无 ARM64 汇编加速，可按需在免检清单或阶段 3 查找 ARM64 加速替代库）。
5. 在 `build_stage2_pending`（及 `_GENERATED_PENDING_IDS`）新增待确认项 `dep_amd64_only_modules`：
   - 触发条件：存在 `status == "arm64-blocked"` 的第三方模块，且该模块既不是已由 `dep_sonic_loader_switch` 单独接管的 `sonic/loader`，也未命中免检清单 `stage_2_switch_list.md`；
   - `options`：
     - `{"id": "upgrade_arm64_version", "label": "阶段 3 升级至支持 ARM64 的更新版本（推荐）"}`
     - `{"id": "replace_arm64_fork", "label": "提供支持 ARM64 的替代模块或本地路径做 replace"}`
     - `{"id": "defer_to_stage4", "label": "保留现状，待阶段 4.0 摸底构建确认实际影响后处置"}`
     - `{"id": "abort", "label": "中止"}`
   - 对 `arm64-pure-go-fallback` **绝不**触发 `dep_amd64_only_modules` 或任何阻塞项。

## Step 3：升级免检清单为三层加载与精确模块名匹配

目标文件：
- `migration/source-migration/go-kunpeng-migration/scripts/tool_registry.py`
- `migration/source-migration/go-kunpeng-migration/scripts/preflight_scan.py`
- `migration/source-migration/go-kunpeng-migration/dependency-analysis/assets/kunpeng_confirmed_template.md`

### 3.1 `tool_registry.py` 增加机器级免检清单键

在 `KEYS` 新增可选文件键：

```python
"confirmed_deps": ("file", "shared machine-level kunpeng_confirmed.md for cross-task ARM64 dependency reuse"),
```

### 3.2 `preflight_scan.py` 三层合并与精确匹配

1. 新增 `load_layered_confirmed_list(task_confirmed: Optional[Path], manifest_path: Path = MANIFEST_DEFAULT) -> List[Dict[str, str]]`：
   - 按优先级从高到低读取并合并（同一 `dep` 以高优先级覆盖低优先级，记录 `source_layer`）：
     1. 任务级清单 `task_confirmed`（`--confirmed` 传入的 `$WORK_DIR/kunpeng_confirmed.md`）→ `layer = "task"`；
     2. 机器级共享清单：先读 `manifest.json` 的 `confirmed_deps` 键，缺省查 `/opt/kunpeng-migration/kunpeng_confirmed.md`（存在时加载）→ `layer = "machine"`；
     3. Skill 内置只读基线（可选）：若 `dependency-analysis/assets/kunpeng_confirmed_builtin.md` 存在则加载 → `layer = "builtin"`（不存在时静默跳过，本步骤不创建带私有信息的内置文件）。
2. 扩展 `parse_confirmed_list(path)`（当前约 L2572-L2598），完全兼容原有 4 列表格，同时支持可选第 5、6 列：
   - 现有 4 列：`ARM 适配分支/commit | ARM URL/路径 | 来源项目 | 备注`；
   - 可选第 5 列 `切换方式`（`version` / `replace` / `path`，缺失时沿用旧推断逻辑）；
   - 可选第 6 列 `触发场景`（`blocked-only` / `perf-upgrade`，缺失时默认为 `all`）。
3. **修复 `render_switch_list`（当前约 L2601-L2634）的脆弱子串匹配**：
   - 现状缺陷：`if entry["dep"] not in blob: continue` 会把 `example.org/foo` 误匹配到 `example.org/foo-bar` 或注释文本。
   - 改为精确结构匹配：
     - 从 `proj["build_system"]["go_mods"]` 收集全部 `requires` 模块字典 `{req_name: req_ver}`；
     - 从 `proj["vendor_binaries"]` 收集文件路径名集合，从 `proj["cgo"]["files"]` 收集库名线索；
     - 对每条免检记录：优先精确匹配 `entry["dep"] in req_map`（精准拿到 `current = req_map[entry["dep"]]`），仅在非 Go 模块路径（不含 `/`）时回退检查 vendor/CGO 词边界匹配 `\b<dep>\b`；
     - 当 `entry["trigger_mode"] == "blocked-only"` 且 `third_party_probe` 已明确该依赖为 `arm64-supported` 时，不自动列入待切换清单；
     - 输出表格保留原有列并增加来源层标注（如 `来源项目 (task|machine)`）。
4. 更新 `dependency-analysis/assets/kunpeng_confirmed_template.md`（当前 33L / 1611B）：补充可选列 `切换方式`（`version` / `replace` / `path`）与 `触发场景`（`blocked-only` / `perf-upgrade`）的字段说明及跨任务共享路径 `/opt/kunpeng-migration/kunpeng_confirmed.md` 说明。

## Step 4：同步 3 份文档并新增定向自测

### 4.1 同步文档（严控 100 行 / 6144 字节上限）

| 文档（相对 Skill 根） | 当前大小 | 上限 | 修改要点 |
| :--- | :--- | :--- | :--- |
| `dependency-analysis/SKILL.md` | 68L / 6130B | 500L | 说明阶段 2 复用只读探针 `go_dep_probe.py` 结果自动区分 `arm64-blocked`、`arm64-pure-go-fallback`、`arm64-supported` 与 `source-unavailable`；说明免检清单按「任务级 > 机器级共享 > 内置基线」合并加载 |
| `dependency-analysis/references/kunpeng-confirmed-write.md` | **93L / 4594B（须控 `<= 100L`）** | 100L / 6144B | 同行补充：长期复用的依赖适配记录可写入机器级 `/opt/kunpeng-migration/kunpeng_confirmed.md`（或用 `tool_registry.py register --key confirmed_deps` 登记），与任务级清单分层合并 |
| `environment-prepare/references/tool-registry.md` | **约 76L / 6120B（须控 `<= 6144B`）** | 100L / 6144B | 精简冗余文字腾出空间后，在键一览补充 `confirmed_deps`（文件，跨任务共享免检清单，可选） |

### 4.2 新增外置自测 `test_go_dep_probe_and_confirmed_layers.py`

在 `migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/` 新增测试文件（全本地临时目录模拟 `vendor/`、`replace` 与 `GOMODCACHE`，零外网、零 `go get`），至少覆盖 8 个用例：

1. `test_probe_detects_arm64_blocked_module_from_gomodcache`：在临时 `GOMODCACHE` 构造仅含 `foo_amd64.go`（无 arm64/通用实现）的模块，项目生产代码 import 该包，断言模块判为 `arm64-blocked`、阶段 2 报告表一自动填 `架构不匹配`，且 `stage_2_pending_items.md` 生成 `dep_amd64_only_modules`。
2. `test_probe_detects_pure_go_fallback_without_blocking`：在临时 `GOMODCACHE` 构造含 `fast_amd64.s` + `fast_amd64.go` + `fast_fallback.go`（`//go:build !amd64`）的模块，断言判为 `arm64-pure-go-fallback`、阶段 2 报告输出「纯 Go 回退性能优化提示」，且**不生成** `dep_amd64_only_modules` 阻塞项。
3. `test_probe_ignores_unimported_amd64_subpackage`：依赖模块主包跨平台，仅未被引用的 `tools/bench_amd64.go` 是 amd64-only，断言项目只 import 主包时模块判为 `arm64-supported`（防误报）。
4. `test_probe_traces_internal_amd64_only_subpackage`：项目 import 模块顶层跨平台包，顶层包 import 同模块 `internal/asm`（仅 amd64），断言能通过内部 import 追踪检出 `arm64-blocked` 或 `arm64-pure-go-fallback`。
5. `test_probe_handles_gomodcache_uppercase_escaping_and_source_unavailable`：验证含大写字母模块名（如 `github.com/Foo/Bar` → `github.com/!foo/!bar@v1.0.0`）能正确命中缓存；缓存中无源码时判为 `source-unavailable` 且零下载、零报错。
6. `test_probe_read_only_never_writes_gomodcache`：把临时 `GOMODCACHE` 设为只读权限（`0555`）运行 `go_dep_probe.py`，断言退出码 `0` 且无任何写入尝试。
7. `test_layered_confirmed_list_priority_and_exact_module_matching`：同时准备任务级与机器级 `kunpeng_confirmed.md`，验证同一依赖任务级覆盖机器级、不同依赖合并；验证 `example.org/foo` **不会**误匹配 `go.mod` 中的 `example.org/foo-bar`。
8. `test_confirmed_list_supports_optional_kind_and_trigger_columns`：验证旧 4 列表格与新 6 列表格（带 `version`/`replace` 与 `blocked-only`/`perf-upgrade`）均能正确解析渲染。

### 最终验收命令

```bash
python3 -B migration/source-migration/go-kunpeng-migration/scripts/go_dep_probe.py --help
python3 -B -c '
import pathlib
root = pathlib.Path("migration/source-migration/go-kunpeng-migration")
for rel in [
    "dependency-analysis/SKILL.md",
    "dependency-analysis/references/kunpeng-confirmed-write.md",
    "dependency-analysis/assets/kunpeng_confirmed_template.md",
    "environment-prepare/references/tool-registry.md",
]:
    p = root / rel
    data = p.read_bytes()
    print(f"{len(data.decode(\"utf-8\").splitlines()):3d}L {len(data):5d}B  {rel}")
'
python3 -B -m pytest \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_evals/test_skill_eval_suite.py \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_go_dep_probe_and_confirmed_layers.py \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_preflight_stage2.py \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_tool_registry.py \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_routes.py \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_cross_route_canary.py \
  -q
find migration/source-migration/go-kunpeng-migration -name "__pycache__" -o -name "*.pyc"
```

通过条件：全部参考文档满足 `<= 100` 行且 `<= 6144` 字节，全部回归用例通过，零外网访问，零字节码残留。
