# 分类 03：Sonic Loader 默认非官方配套与子模块切换执行方案

> 已归档，仅供追查历史。状态和替代文档见[归档索引](../../README.md)。

适用对象为接手实施的编码 Agent。问题背景见 [多路线协同与隔离现状问题分析-20261223.md](../多路线协同与隔离现状问题分析-20261223.md) 第五章与第六章 6.1，总排程与公共红线见 [README.md](README.md)。本方案聚焦 Sonic Native JIT 依赖的非官方 ARM64 Sonic Loader 受控落盘、预检识别、补丁可移植性提示，以及 `state_manager.py switch` 对多模块子目录 `go.mod`/`go.sum` 的校验补齐。

## 前置条件与执行红线

1. 合入顺序：
   - Step 1 与 Step 2（仅修改 `tool-sources.json`、`tool_registry.py`、`asm2arm_build.py`）可在构建时机方案 Step 1 之后随时并行开发；
   - Step 3（修改 `preflight_scan.py`）须在 [01-预检文件划界与分析器隔离执行方案.md](01-预检文件划界与分析器隔离执行方案.md) 合入后执行；
   - Step 4（修改 `state_manager.py`）须在 [02-多工作流台账分片与门禁隔离执行方案.md](02-多工作流台账分片与门禁隔离执行方案.md) 合入后执行。
2. 允许修改的正式文件清单（严格限定）：
   - `migration/source-migration/go-kunpeng-migration/environment-prepare/assets/tool-sources.json`
   - `migration/source-migration/go-kunpeng-migration/scripts/tool_registry.py`
   - `migration/source-migration/go-kunpeng-migration/scripts/asm2arm_build.py`
   - `migration/source-migration/go-kunpeng-migration/scripts/preflight_scan.py`
   - `migration/source-migration/go-kunpeng-migration/scripts/state_manager.py`
   - `migration/source-migration/go-kunpeng-migration/dependency-analysis/SKILL.md`
   - `migration/source-migration/go-kunpeng-migration/source-migration-scan/references/native-loader-prepare.md`
   - `migration/source-migration/go-kunpeng-migration/environment-prepare/references/tool-registry.md`
   - `migration/source-migration/go-kunpeng-migration/dependency-analysis/references/kunpeng-confirmed-write.md`
3. 严禁触碰的范围：
   - 严禁把非官方 AVO 实现设为默认方案（已拍板共识：官方 `avo` 项目默认走 Skill 内置 Plan 9 路线）；
   - 严禁在代码中凭空编造未经验证的远端 commit hash 或版本号；锁定版本字段通过配置或参数显式注入，未锁定时必须在输出中诚实标出 `pinned: false`；
   - 不得改动 `asm2arm_build.py setup`「只执行 `build_tool.sh`、不自行构建 LLVM、不自行 cmake 构建 `asm2arm_tool`」的既有硬约束；
   - 不得因为缺少 `loader/` 目录而破坏纯 SL 模式下的 `resolve_toolchain()["ready"]` 既有判定（确保现有 `test_asm2arm_build.py` 零回归）。
4. 文档体积红线（特别注意）：
   - `environment-prepare/references/tool-registry.md` 当前已达 **76 行 / 6120 字节**，距 6144 字节上限仅余 24 字节，修改时必须先压缩冗余表述腾出约 250 字节再写入新键；
   - `dependency-analysis/references/kunpeng-confirmed-write.md` 当前已达 **93 行 / 4594 字节**，距 100 行上限仅余 7 行，修改时不得新增空行或多余大节。

## Step 0：基线核对

```bash
git rev-parse --short HEAD
git status --short
python3 -B -m pytest \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_asm2arm_build.py \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_tool_registry.py \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_state_manager_gate.py \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_evals/test_skill_eval_suite.py \
  -q
```

通过条件：上述基线用例全绿。

## Step 1：集中配置非官方 Sonic Loader 源并注册 `sonic_loader_dir` 键

### 1.1 `environment-prepare/assets/tool-sources.json`

在顶层新增 `unofficial_go_deps` 配置对象，作为 Sonic Loader 等受控非官方依赖的单一配置源（替代多处硬编码）：

```json
"unofficial_go_deps": {
  "sonic_loader": {
    "upstream_module": "github.com/bytedance/sonic/loader",
    "repo": "https://gitcode.com/clq716/sonic.git",
    "branch": "main",
    "pinned_ref": "",
    "subpath": "loader",
    "remote_replace_module": "",
    "remote_replace_version": "",
    "notes": "与 asm2arm_tool 同源。发布或部署时可在 pinned_ref / remote_replace_version 中钉死已验证 tag 或 commit；为空时仅允许记录实测 commit 并标注 unpinned。"
  }
}
```

### 1.2 `scripts/tool_registry.py`

在 `KEYS` 字典（当前约 L32-L50，紧邻 `asm2arm_commit`）新增一条目录键（直接复用 Step 1 构建时机方案已落地的 `dir` 类型校验）：

```python
"sonic_loader_dir": ("dir", "local ARM64-capable sonic/loader directory cloned with asm2arm_tool (Sonic Native JIT only)"),
```

## Step 2：修复 `asm2arm_build.py setup` 同步检出并登记 `loader/`

目标文件：`migration/source-migration/go-kunpeng-migration/scripts/asm2arm_build.py`。

### 2.1 读取集中配置并支持锁定 ref

1. 新增常量 `ASM2ARM_LOADER_SUBPATH = "loader"`。
2. 新增辅助函数 `_load_sonic_loader_source() -> Dict[str, Any]`：经 `script_common.load_tool_sources()` 读取 `unofficial_go_deps.sonic_loader`，缺失时回退到 `ASM2ARM_REPO_DEFAULT` / `ASM2ARM_BRANCH_DEFAULT` / `ASM2ARM_LOADER_SUBPATH`。
3. 在 `setup` 子命令参数解析器新增可选参数 `--asm2arm-ref`（默认空串；若显式传入或配置中 `pinned_ref` 非空，优先使用该锁定 tag/commit）。

### 2.2 更新 `cmd_setup`（当前约 L572-L668）的稀疏克隆与登记

1. 定义 `loader_src = tool_dir / ASM2ARM_LOADER_SUBPATH`。
2. 首次克隆时（`not tool_src.is_dir()`）：
   - 当指定了 `pinned_ref` 时：克隆后执行 `git -C <tool_dir> fetch --depth=1 origin <pinned_ref>` 与 `git -C <tool_dir> checkout --detach FETCH_HEAD`（不漂浮在 `main` HEAD 上）；
   - 将 `sparse-checkout set` 从单路径改为同时检出两个子目录：
     ```python
     _run_checked([git_bin, "-C", str(tool_dir), "sparse-checkout", "set", ASM2ARM_TOOL_SUBPATH, ASM2ARM_LOADER_SUBPATH])
     ```
3. 升级旧克隆场景（机器上已存在 `tool_src`，但历史上只检出了 `tools/asm2arm_tool` 而缺 `loader/`）：
   - 若 `tool_src.is_dir()` 且 `not loader_src.is_dir()` 且 `(tool_dir / ".git").exists()`：自动执行 `git -C <tool_dir> sparse-checkout add loader` 补检出（失败时记录警告但不阻断 SL 模式）。
4. 核实 `loader/` 的 ARM64 覆盖状态（只读扫描，不编译）：
   - 新增辅助函数 `_inspect_loader_dir(loader_dir: Path) -> Dict[str, Any]`：核查 `loader_dir.is_dir()`、`go.mod` 存在以及目录下存在含 `_arm64.` 文件名或头部含 `arm64` 构建约束的非测试 `.go` 文件，返回 `{"exists": bool, "has_gomod": bool, "has_arm64": bool, "arm64_files": [...]}`。
5. 将以下字段写入 `cache_doc`（`build/asm2arm_toolchain.json`）：
   - `"sonic_loader_dir"`: `str(loader_src.resolve())`（存在时）或 `None`
   - `"sonic_loader_has_arm64"`: `bool(loader_info["has_arm64"])`
   - `"asm2arm_pinned"`: `bool(pinned_ref)`
   - `"asm2arm_pinned_ref"`: `pinned_ref`
6. 在 `_register_toolchain`（当前约 L541-L558）的同步键列表中加入 `"sonic_loader_dir"`（仅当 `loader_info["has_gomod"]` 为真且目录存在时写入 `manifest.json`）。

### 2.3 更新 `resolve_toolchain` 与 `cmd_check_env`（当前约 L472-L520、L1946）

1. `resolve_toolchain` 从 `tc_cache`、`manifest` 以及 `Path(asm2arm_tool).parents` 附近的 `loader/` 定位 `sonic_loader_dir`，在返回字典新增：
   - `"sonic_loader_dir"`: 绝对路径或 `None`
   - `"sonic_loader_ready"`: `bool(loader_info["has_gomod"] and loader_info["has_arm64"])`
   - `"asm2arm_pinned"`: `bool(tc_cache.get("asm2arm_pinned"))`
2. 保持 `ready` 与 `missing` 的原有计算不变（不把 `sonic_loader_dir` 缺失计入 SL 模式的 `missing`，保证纯 SL 任务和既有测试行为一致）。

### Step 1–2 验收

```bash
python3 -B -m pytest \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_asm2arm_build.py \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_tool_registry.py \
  -q
```

## Step 3：预检自动识别官方 `sonic/loader` 并生成待确认切换项

目标文件：`migration/source-migration/go-kunpeng-migration/scripts/preflight_scan.py`（须在分类 01 合入后执行）。

### 3.1 新增 `_inspect_sonic_loader_dep(build_sys, host)`

1. 从 `script_common.load_tool_sources()` 读取 `unofficial_go_deps.sonic_loader`（默认 `upstream_module = "github.com/bytedance/sonic/loader"`）。
2. 遍历 `build_sys.get("go_mods")`（若为空则取 `build_sys.get("go_mod")`），检索所有 `requires` 与 `replaces`：
   - 记录匹配到的模块 `gomod_path`、`locked_version`、`has_replace`、`replace_target`；
   - 统计宿主机工具探测中的 `sonic_loader_dir` 与 `sonic_loader_ready`（在 `probe_host` 调用 `_asm2arm_resolve_tc` 处顺带透传这两个字段到 `host.tools`）。
3. 写入 `project.generators["sonic_loader"]`：
   ```json
   {
     "detected": true,
     "upstream_module": "github.com/bytedance/sonic/loader",
     "gomod_path": "go.mod",
     "locked_version": "v0.1.1",
     "has_replace": false,
     "replace_target": "",
     "needs_switch_review": true,
     "default_repo": "https://gitcode.com/clq716/sonic.git",
     "default_subpath": "loader",
     "local_loader_dir": "/opt/kunpeng-migration/tools/asm2arm_tool/loader",
     "local_loader_ready": true
   }
   ```
   当 `detected` 为真且 `not has_replace` 时，置 `needs_switch_review = True`。

### 3.2 生成阶段 2 待确认项 `dep_sonic_loader_switch`

1. 在 `build_stage2_pending`（以及 `_GENERATED_PENDING_IDS` 集合，防止重跑时作为模型追加项残存）新增项 `dep_sonic_loader_switch`：
   - 触发条件：`proj.get("generators", {}).get("sonic_native")` 为真，且 `proj.get("generators", {}).get("sonic_loader", {}).get("needs_switch_review")` 为真。
   - `question`：`"项目依赖官方 github.com/bytedance/sonic/loader（<locked_version>），官方版本可能缺少 ARM64 实现。Sonic Native JIT 路线如何处理 loader 依赖？"`
   - `options`：
     - `{"id": "remote_replace_or_require", "label": "优先切换为可拉取的 ARM64 适配版（改 require 或远端模块 replace，补丁可移植，推荐）"}`
     - `{"id": "local_replace_loader", "label": "使用本地克隆的同源仓 loader/ 做 replace（仅受限离线环境，导出补丁含本机路径）"}`
     - `{"id": "keep_locked_verified", "label": "已核实当前锁定版本内置 ARM64 实现，保持不变"}`
     - `{"id": "fallback_sl_exception", "label": "无可用 ARM64 loader 版本，按例外登记改走静态链接 (SL)"}`
   - `context`：写明同源仓地址、子目录与本机 `local_loader_dir` 状态，重申严禁仅凭官方版或本机缓存静默改走 SL。

## Step 4：升级 `state_manager.py switch` 支持子模块 `go.mod` 与本机路径告警

目标文件：`migration/source-migration/go-kunpeng-migration/scripts/state_manager.py`（须在分类 02 合入后执行）。

### 4.1 修复 `_verify_switch_item`（当前约 L3102-L3151）支持多模块子目录 `go.mod` / `go.sum`

现状问题：代码写死了 `gomod = proj / "go.mod"` 与 `gosum = proj / "go.sum"`，当多模块项目在子目录（如 `submod/go.mod`）执行 `switch` 时会查错文件。

修改规格：

1. 新增辅助函数 `_switch_mod_files(proj: Path, entry: Dict[str, Any]) -> Tuple[List[Path], List[Path]]`：
   - 从 `entry.get("files") or []` 中筛出文件名等于 `go.mod` 的路径列表 `gomods`，以及文件名等于 `go.sum` 的路径列表 `gosums`；
   - 若 `gomods` 为空，回退为 `[proj / "go.mod"]`；若 `gosums` 为空，对每个 `gm` 自动匹配同目录 `gm.with_name("go.sum")`（无则回退 `[proj / "go.sum"]`）。
2. `--kind replace` 校验：要求 `gomods` 中至少存在 1 个文件，且所有登记的 `go.mod` 均存在且其中至少 1 个（若仅登记单个 `go.mod` 即该文件）真实包含 `replace` 目标 `target`。
3. `--kind version` 校验：对每个登记的 `go.mod`（及对应同目录 `go.sum`）逐一校验 `require <dep> <target>` 与 `go.sum` 条目存在；任意缺失即报出具体相对路径（例如 `submod/go.mod does not require ...`）。

### 4.2 本机绝对/相对路径 `replace` 的补丁可移植性标注

1. 在 `cmd_switch`（`--action plan` 与 `--action verify`）中，当 `kind == "replace"` 且 `target` 属于本地文件系统路径形态（以 `.` 或 `/` 开头，或 `Path(target).is_absolute()`）时，在 `switch_items` 条目上写入：
   ```python
   entry["portable_warning"] = True
   entry["portable_warning_detail"] = (
       f"replace target {target!r} points to a host-local path; "
       "migration.patch will fail on another machine until replaced by a reachable module version or adjusted path"
   )
   ```
   远端 `module@version` 形态则置 `entry["portable_warning"] = False`。
2. 在 `_gate_common`（分类 02 拆分后的公共门禁）中：对 `portable_warning is True` 的 `switch_items` 追加一条明确的 `warnings`（不阻断离线交付，但强制暴露在 `gate` 输出里）。
3. 在 `_render_summary_advisory` / 交付报告渲染中：凡存在 `portable_warning` 的切换项，在交付风险提示中单列一行告警（写明依赖名、受影响 `go.mod` 与本地路径），提醒用户换机应用补丁或 x86 验编译前调整该路径。

### 4.3 在 `_gate_sonic_native` 中补齐 JIT loader 切换校验

在分类 02 建立的 `_gate_sonic_native` 中追加一条规则：

- 若存在 `mode == "JIT"` 且 `status == "done"` 的 `sonic_native_targets`，且 `preflight.json` 标记了 `generators.sonic_loader.needs_switch_review is True`：
  - 当阶段 3 决策 `dep_sonic_loader_switch` 为 `remote_replace_or_require` 或 `local_replace_loader` 时，要求 `doc["switch_items"]` 中存在 `dep == "github.com/bytedance/sonic/loader"` 且 `status == "verified"` 的切换记录；否则在 `gate` 报错拦截，防止未经 `switch` 留痕直接手改 `go.mod`。
  - 当决策为 `fallback_sl_exception` 时，禁止同时出现 `mode == "JIT"` 的已完成条目，确保模式与决策一致。

## Step 5：同步文档并新增定向自测

### 5.1 同步 4 份文档（严查 100 行 / 6144 字节红线）

| 文档（相对 Skill 根） | 当前大小 | 上限 | 必须更新的内容 |
| :--- | :--- | :--- | :--- |
| `dependency-analysis/SKILL.md` | 68L / 6130B | 500L | 补充 `preflight.json` 自动输出 `generators.sonic_loader` 与 `dep_sonic_loader_switch`，远端固定版本优先于本机路径 `replace` |
| `source-migration-scan/references/native-loader-prepare.md` | 49L / 4194B | 100L / 6144B | 写明 `asm2arm_build.py setup` 同步检出 `tools/asm2arm_tool` 与 `loader/` 并登记 `sonic_loader_dir`，支持 `--asm2arm-ref` 锁定版本；强调远端模块替换优先，本地路径 `replace` 会在交付报告标注不可移植提示 |
| `environment-prepare/references/tool-registry.md` | **76L / 6120B（仅余 24 B）** | 100L / 6144B | 先精简既有表格与第 1/4 节中的重复修饰语腾出 ~250 B，再加入 `sonic_loader_dir`（目录，Sonic Native JIT 可选） |
| `dependency-analysis/references/kunpeng-confirmed-write.md` | **93L / 4594B（仅余 7 行）** | 100L / 6144B | 同行补充说明：多模块子目录切换在 `--files` 传入子模块 `go.mod`/`go.sum` 相对路径；本地路径 `replace` 会记入 `portable_warning` 并在交付报告提示 |

### 5.2 新增外置自测 `test_sonic_loader_and_submodule_switch.py`

在 `migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/` 新增测试文件（全部使用本地临时 git 裸仓库与临时工作副本，零外网访问），至少覆盖 7 个用例：

1. `test_setup_sparse_checks_out_loader_and_registers_sonic_loader_dir`：用本地 `git init` 构造含 `tools/asm2arm_tool/`（含桩 `scripts/build_tool.sh`、`scripts/link.ld`）与 `loader/`（含 `go.mod`、`loader_arm64.go`）的本地仓库，运行 `asm2arm_build.py setup --asm2arm-repo <本地路径> --skip-build-tool-script`，断言 `loader/` 被检出、`sonic_loader_dir` 写入 `manifest.json` 与 `asm2arm_toolchain.json`、`check-env` 报告 `sonic_loader_ready is True`。
2. `test_setup_with_pinned_ref_records_pinned_true`：在本地仓库打 tag `v0.1.0-arm64`，传 `--asm2arm-ref v0.1.0-arm64` 验证检出对应 commit 且 `asm2arm_pinned is True`。
3. `test_preflight_detects_official_sonic_loader_and_emits_pending_item`：构造依赖 `github.com/bytedance/sonic/loader v0.1.1` 且无 `replace` 的 Sonic Native 项目，断言 `generators.sonic_loader.needs_switch_review is True` 且 `stage_2_pending_items.md` 含 `dep_sonic_loader_switch`。
4. `test_switch_verify_supports_submodule_gomod_and_gosum`：多模块项目在 `submod/go.mod` 与 `submod/go.sum` 执行 `--kind version` 与 `--kind replace`，断言根 `go.mod` 不含目标时 `--files submod/go.mod submod/go.sum` 校验通过，缺条目时准确报 `submod/go.mod` 错误。
5. `test_switch_local_replace_sets_portable_warning_and_renders_advisory`：执行 `--kind replace --target /tmp/local_loader`，断言 `switch_items` 记 `portable_warning is True`，`gate` 输出对应告警，`render` 报告含路径可移植性提醒；改为远端 `module@v1.0.0` 时 `portable_warning is False`。
6. `test_gate_blocks_sonic_jit_when_loader_switch_not_verified`：Sonic Native JIT 条目已完成且决策为 `remote_replace_or_require`，但缺少 `verified` 的 `sonic/loader` 切换项 → `gate` 失败；补齐 `verified` 切换后 `gate` 通过。
7. `test_tool_registry_accepts_sonic_loader_dir_and_rejects_file`：验证 `sonic_loader_dir` 接受目录、拒绝普通文件。

### 最终验收命令

```bash
python3 -B -c '
import pathlib
root = pathlib.Path("migration/source-migration/go-kunpeng-migration")
for rel in [
    "dependency-analysis/SKILL.md",
    "source-migration-scan/references/native-loader-prepare.md",
    "environment-prepare/references/tool-registry.md",
    "dependency-analysis/references/kunpeng-confirmed-write.md",
]:
    p = root / rel
    data = p.read_bytes()
    print(f"{len(data.decode(\"utf-8\").splitlines()):3d}L {len(data):5d}B  {rel}")
'
python3 -B -m pytest \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_evals/test_skill_eval_suite.py \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_sonic_loader_and_submodule_switch.py \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_asm2arm_build.py \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_tool_registry.py \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_preflight_stage2.py \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_state_manager_gate.py \
  migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_cross_route_canary.py \
  -q
find migration/source-migration/go-kunpeng-migration -name "__pycache__" -o -name "*.pyc"
```

通过条件：3 篇参考文档均 `<= 100` 行且 `<= 6144` 字节，全部回归通过，零字节码残留。
