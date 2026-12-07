# 工具依赖的机器级登记

> 适用场景：新机器首次准备工具、预检报告工具缺失，或要确认某个工具装在哪里时读取。已登记的工具由所有迁移任务共用，不再随任务重复安装。任务内的源码缓存与模块代理不在本页范围（见 [offline-dependencies.md](offline-dependencies.md)）。

## 1. 一台机器一份登记表

登记表固定为 `/opt/kunpeng-migration/manifest.json`。工具本体统一放在 `/opt/kunpeng-migration/` 下；已有安装可以留在原处，登记它的绝对路径即可。

| 子目录 | 内容 |
| :--- | :--- |
| `go<版本>/` | 各版本 Go，一个版本一个目录 |
| `custom-llvm-install/`、`asm2arm_tool/` | 定制 LLVM19 与 `asm2arm_tool`，由 `asm2arm_build.py setup --prefix` 安装 |
| `bin/` | 需要包装脚本启动的工具，放进 `PATH` |
| `devkit/`、`ghidra*/`、`jdk*/`、`tiancheng*/` | 其余可选工具 |
| `manifest.json` | 登记表，每次改动前自动留 `manifest.json.bak-<时间戳>` |

用 `scripts/tool_registry.py` 读写登记表：`list` 查看（路径失效的键标 `MISSING`），`register --key K --path P` 登记，`go-add --path P` 追加 Go 版本，`unset --key K` 移除。脚本拒绝表外的键名、不存在的路径和非绝对路径，改动前先备份。

## 2. 键一览

| 键 | 值 | 用途 |
| :--- | :--- | :--- |
| `go` | Go 根目录或 `bin/go` | 工程主 Go 的候选（`PATH` 中的 `go` 优先） |
| `go_cpg` | 同上 | 构建 CPG 提取器，需 1.23 及以上 |
| `go_extra` | 上述形式的列表 | 其他版本，兼容版构建从中选择 |
| `custom_llvm_clang`、`asm2arm_tool`、`asm2arm_link_ld` | 可执行文件、可执行文件、`link.ld` | 把 C 与汇编转成 ARM64 Plan 9 的工具链 |
| `asm2arm_repo`、`custom_llvm_url`、`custom_llvm_branch` | 仓库地址、仓库地址、分支 | `setup` 省略来源参数时的默认值 |
| `devkit`、`benchstat` | 可执行文件 | DevKit 扫描、基准对比 |
| `objdump`、`readelf` | 可执行文件 | 二进制检查 |
| `java` | JDK 目录或 `java` | Ghidra 反编译 |
| `ghidra_headless` | Ghidra 目录或 `analyzeHeadless` | Ghidra 反编译 |
| `tiancheng` | 可执行文件 | 天秤向量化建议 |

## 3. 查找顺序

| 工具 | 依次查找 |
| :--- | :--- |
| Go | `PATH` → `go` → `go_cpg` → `go_extra` → `/usr/local`、`/opt`、`/opt/kunpeng-migration` 下的 `go*` → 已找到 Go 的同级 `go*` |
| 构建 `plan9-cfg` / `go2c` 的 Go | `--build-go`/`--go` → 登记表 `go_cpg`、`go`、`go_extra` → `preflight.json` 的 `host.tools.go_cpg` 与 `go_installations` → `PATH`；按 `go.mod` 最低版本过滤 |
| 定制 LLVM19、`asm2arm_tool`、`link.ld` | 命令行参数 → 任务缓存 `build/asm2arm_toolchain.json` → 登记表 → 环境变量 → `$WORK_DIR/build` → `/opt/kunpeng-migration` 固定路径 → `PATH`（clang 须通过 `--go-frame` 探测） |
| JDK | 登记表 → `JAVA_HOME` → `/opt/kunpeng-migration/jdk*`、`/opt/jdk*`、`/usr/lib/jvm/*` → `PATH`；逐个探测版本，取满足 `>= 17` 的最高版本 |
| Ghidra | 登记表 → `GHIDRA_INSTALL_DIR` → `/opt/kunpeng-migration`、`/opt` 下的 `ghidra*/support/analyzeHeadless` 与 `ghidra*/*/support/analyzeHeadless` → `PATH` |
| 天秤 | 命令行参数 → `TIANCHENG_BIN` → 登记表 → `/opt/kunpeng-migration`、`/opt` 下的 `tiancheng*/tiancheng` 与 `tiancheng*/*/tiancheng` → `PATH` |
| DevKit | 登记表 → `/opt/kunpeng-migration/devkit/devkit`、`/opt/kunpeng-migration/bin/devkit` → `PATH` |
| benchstat、objdump | 登记表 → 固定路径（`/opt/kunpeng-migration/benchstat/benchstat`、`/opt/kunpeng-migration/custom-llvm-install/bin/llvm-objdump`）→ `PATH` |
| readelf | 登记表 → `PATH`（`llvm-readelf` 备选） |

`preflight.json` 的 `host.tools.go_installations[0].path` 是工程主 Go（`PROJECT_GO`），`compat_go` 是低于主版本的最接近版本；兼容版构建在全部已发现的 Go 里选满足 `go.mod` 的最旧版本。

## 4. 新机器的准备步骤

```bash
S="$SKILL_DIR/scripts"; R="python3 -B $S/tool_registry.py"
# 1) Go：解压到机器级目录后登记（以 1.23.12 与 1.16.15 为例）
tar -xzf go1.23.12.linux-arm64.tar.gz -C /tmp && mv /tmp/go /opt/kunpeng-migration/go1.23.12
tar -xzf go1.16.15.linux-arm64.tar.gz -C /tmp && mv /tmp/go /opt/kunpeng-migration/go1.16.15
$R register --key go_cpg --path /opt/kunpeng-migration/go1.23.12; $R go-add --path /opt/kunpeng-migration/go1.16.15
# 2) 定制 LLVM19 与 asm2arm_tool：源码构建一次并自动登记，见 native-loader-migration.md 第 2 节
python3 -B "$S/asm2arm_build.py" setup --prefix /opt/kunpeng-migration --work-dir "$WORK_DIR" \
  --asm2arm-repo <URL> --custom-llvm-url <URL>
# 3) 可选工具：装好后登记（JDK、Ghidra、天秤的下载与验证见 ghidra-tiancheng-install.md）
$R register --key devkit --path /opt/kunpeng-migration/devkit/devkit
$R register --key java --path /opt/kunpeng-migration/jdk-21
$R register --key ghidra_headless --path /opt/kunpeng-migration/ghidra-11.4
$R register --key tiancheng --path /opt/kunpeng-migration/tiancheng/tiancheng
$R list
```

## 5. 约定与正反例

- 写 `/opt/kunpeng-migration` 需要相应权限。普通用户请管理员执行一次，或把工具装到家目录后登记绝对路径。
- 不要全局 `export GOROOT`：它会让机器上所有版本的 `go` 共用一个根目录，登记多个版本就失去意义。要用某个版本时把它的 `bin` 放进 `PATH`。
- 正例：`asm2arm_build.py check-env` 返回 `ready: true` 后直接生成内核，不再执行 `setup`。
- 反例：每个任务在 `$WORK_DIR/build` 下重新解压一份 Go，或重新构建定制 LLVM19。
- 反例：手工往登记表里写 `devkits`（拼错的键），预检照样报缺失。

## 6. 异常

| 现象 | 处理 |
| :--- | :--- |
| `tool_registry.py` 退出码 2（`NOT_WRITABLE`） | 请管理员执行，或用 `--manifest` 指向有写权限的文件后交管理员合并 |
| 登记后预检仍报缺失 | 运行 `tool_registry.py list`，确认该键为 `ok` 且路径可执行；修正后重跑阶段 1 |
| 机器上同一工具有多份安装 | 保留登记的一份；其余列成清单交用户确认，未经确认不删除 |
| 登记表损坏 | 取最新的 `manifest.json.bak-*` 覆盖，再运行 `list` 核对 |
