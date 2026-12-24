# 工具依赖的机器级登记

> 适用场景：阶段 1 自动安装失败要手动补装、新机器准备工具、预检报工具缺失，或要确认工具装在哪里时读取。已登记的工具由所有任务共用；任务内的源码缓存与模块代理见 [offline-dependencies.md](offline-dependencies.md)。

## 1. 一台机器一份登记表

登记表固定为 `/opt/kunpeng-migration/manifest.json`，每次改动前自动留 `manifest.json.bak-<时间戳>`。

工具放 `/opt/kunpeng-migration/tools/` 下：`go<版本>/`、`ai-migration/`、`benchstat/`、`bazel-<版本>/`。仅 Sonic Native 项目另需 `asm2arm_tool/`（稀疏克隆 `tools/asm2arm_tool` 与 `loader/`）与可选的 `custom-llvm-install/`。

已有安装可以留在原处，登记绝对路径即可。

阶段 1 由 `scripts/tool_installer.py` 按 `preflight.json` 缺失项自动安装并登记；覆盖不到或失败的项按本页手动补装后登记。

用 `scripts/tool_registry.py` 读写：`list` 查看（失效键标 `MISSING`）、`register --key K --path P` 登记、`go-add --path P` 追加 Go 版本、`unset --key K` 移除；拒绝表外键名、不存在或非绝对路径。

## 2. 键一览

| 键 | 值 | 用途 |
| :--- | :--- | :--- |
| `go` | Go 根目录或 `bin/go` | 工程主 Go 的候选（`PATH` 中的 `go` 满足 `go.mod` 时优先） |
| `go_cpg` | 同上 | 构建 CPG 提取器，需 1.23 及以上 |
| `go_extra` | 上述形式的列表 | 其他版本，兼容版构建从中选择 |
| `gomodcache` | 目录 | 机器级共享 Go 模块缓存，默认 `/opt/kunpeng-migration/cache/gomodcache` |
| `clang` | 可执行文件或安装根目录 | 系统 Clang，供 `c2plan9.py` 交叉编译并转化 ARM64 Plan 9 `.s` |
| `custom_llvm_clang`、`asm2arm_tool`、`asm2arm_link_ld` | 可执行文件、可执行文件、`link.ld` | 仅 Sonic Native 专有链使用；`custom_llvm_clang` 记录 `build_tool.sh` 装出的 `--go-frame` clang |
| `asm2arm_repo`、`asm2arm_branch`、`asm2arm_commit` | 仓库、分支与 commit | 仅 Sonic Native 专有链记录来源 |
| `ai_migration`、`benchstat` | 可执行文件 | AI Migration Tool 源码迁移扫描、基准对比 |
| `objdump`、`readelf` | 可执行文件 | ELF 检查（`c2plan9.py` 优先用内置 reader 或 `objdump`） |
| `sonic_loader_dir` | 目录 | 与 `asm2arm_tool` 同步检出的 `loader/` 目录，仅 Sonic Native JIT 可选 |
| `confirmed_deps` | 文件 | 跨任务共享的机器级免检清单 `kunpeng_confirmed.md` |

## 3. 查找顺序

| 工具 | 依次查找 |
| :--- | :--- |
| Go | `PATH` → `go` → `go_cpg` → `go_extra` → `/usr/local`、`/opt`、`/opt/kunpeng-migration`、`/opt/kunpeng-migration/tools` 下的 `go*` → 已找到 Go 的同级 `go*` |
| 构建 `plan9-cfg` 的 Go | 预检优先采用登记的 `go_cpg`，其次选满足版本的 Go。阶段 4 必须把已确认的 `asm_judgment_context.go_bin` 传给 `prepare --build-go`，项目版本单独指定 |
| 系统 `clang` | 登记表 `clang` → `PATH` → `/usr/bin/clang` → `/opt/kunpeng-migration/tools/clang/bin/clang` → `/opt/kunpeng-migration/llvm-19/bin/clang` |
| `objdump`、`benchstat` | 登记表 → `PATH`（含 `llvm-objdump` / `/opt/kunpeng-migration/tools/benchstat/benchstat`） |
| 定制 LLVM19、`asm2arm_tool`、`link.ld`（仅 Sonic Native） | 命令行参数 → `build/asm2arm_toolchain.json` → 登记表 → `/opt/kunpeng-migration/tools` → `/opt/kunpeng-migration` → `PATH` |
| AI Migration Tool | 登记表 → `/opt/kunpeng-migration/tools/ai-migration/ai-migration`、`/opt/kunpeng-migration/tools/DevKit-AI-Migration-Tool-Linux-Kunpeng/ai-migration` → `PATH` |
| readelf | 登记表 → `PATH`（`llvm-readelf` 备选） |

`preflight.json` 的 `host.tools.project_go` 是工程主 Go（`PROJECT_GO`），即上述顺序中第一个满足 `go.mod` 中 `go` 行的 Go；`compat_go` 是低于主版本且满足 `go` 行的最旧版本。`toolchain` 行写的版本不作为最低要求，因为构建固定 `GOTOOLCHAIN=local`，Go 此时只检查 `go` 行；但低于 1.21 的 Go 不认识 `toolchain` 指令，所以有这一行时最低要求按不低于 1.21 计算。

## 4. 手动补装步骤（阶段 1 自动安装失败或覆盖不到时）

```bash
S="$SKILL_DIR/scripts"; R="python3 -B $S/tool_registry.py"
# 1) Go：解压并登记
sudo mkdir -p /opt/kunpeng-migration/tools
tar -xzf go1.23.12.linux-arm64.tar.gz -C /tmp && sudo mv /tmp/go /opt/kunpeng-migration/tools/go1.23.12
tar -xzf go1.16.15.linux-arm64.tar.gz -C /tmp && sudo mv /tmp/go /opt/kunpeng-migration/tools/go1.16.15
$R register --key go_cpg --path /opt/kunpeng-migration/tools/go1.23.12; $R go-add --path /opt/kunpeng-migration/tools/go1.16.15
# 2) Clang 与其余工具
$R register --key clang --path /usr/bin/clang
$R register --key ai_migration --path /opt/kunpeng-migration/tools/ai-migration/ai-migration
$R list
```

补装后重跑 `preflight_scan.py … --stage-reports 1 --summary` 刷新 `preflight.json` 与 `PROJECT_GO`。

## 5. 约定与正反例

- 写 `/opt/kunpeng-migration` 需要相应权限。阶段 1 的 `tool_installer.py` 写不进去时直接失败并说明原因，不静默降级；普通用户请管理员执行一次，或用 `--no-sudo --tools-root <可写目录>` 后登记绝对路径。
- 不要全局 `export GOROOT`：它让所有版本的 `go` 共用一个根目录，登记多个版本就失去意义；用某个版本时把它的 `bin` 放进 `PATH`。
- 正例：`c2plan9.py` 直接调用已登记或系统 `clang`，无需重建任何编译器。
- 反例：每个任务在 `$WORK_DIR/build` 下重新解压 Go 或编译非必要的定制编译器。
- 反例：手工往登记表里写 `ai-migration`（键名是 `ai_migration`），预检照样报缺失。

## 6. 异常

| 现象 | 处理 |
| :--- | :--- |
| 退出码 2（`NOT_WRITABLE`） | 请管理员执行，或用 `--manifest` 指向可写文件后交管理员合并 |
| 登记后预检仍报缺失 | `tool_registry.py list` 确认该键为 `ok` 且路径可执行，修正后重跑阶段 1 |
| 同一工具有多份安装 | 保留登记的一份；其余列清单交用户确认，未经确认不删除 |
| 登记表损坏 | 取最新的 `manifest.json.bak-*` 覆盖，再运行 `list` 核对 |
