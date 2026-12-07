# 内部渠道工具的安装登记（天秤、定制 LLVM19 与 asm2arm_tool）

> 适用场景：阶段 1 报 `env_tiancheng` 或 `env_asm2arm_toolchain` 待确认项，用户选择「安装并登记」时读取。公开渠道可下载的工具见 [build-tools-reference.md](build-tools-reference.md)、[devkit-download.md](devkit-download.md) 与 [ghidra-jdk-install.md](ghidra-jdk-install.md)；通用校验要求见 [download-verification.md](download-verification.md)。

本页工具都没有公开下载地址，必须由用户或内部渠道提供。禁止凭猜测拼 URL：装不上事小，装上来源不明的同名二进制事大。

## 1. 天秤 `tiancheng`（可选，C 种子向量化建议）

**没有公开下载渠道。** 已核实（2026-12）：

- 华为云鲲鹏镜像 `mirrors.huaweicloud.com/kunpeng/` 全目录（含 `archive/DevKit/Packages/` 全部子目录、`Tuning_kit`、`compiler`、`Kunpeng_SDK`、`kunpeng_solution`、`Kunpeng_app`、`openlab`、`dist`）无天秤包；
- 官方完整包 `DevKit-All-25.3.0-Linux-Kunpeng.tar.gz` 内只有 Affinity-Analyzer、Debugger、Devtools、Java-Perf、Porting-Advisor、Sys-Diagnosis、Sys-Perf，无 `tiancheng`；
- 鲲鹏社区 DevKit 下载页与导航（系统迁移、应用迁移、开发、编译调试、调优诊断、DevKit AI）无天秤入口。

获取方式：向内部渠道索取压缩包（形如 `tiancheng-<版本>-Linux-Kunpeng.tar.gz`，自带 Clang，与定制 LLVM19 相互独立）。拿到后按下面四步走，缺一步都不要登记。

```bash
PKG=tiancheng-<版本>-Linux-Kunpeng.tar.gz          # 写实际版本号，不写「最新版」
sha256sum "$PKG" | tee "$PKG.sha256"                # 本地留一份摘要，交付报告里写明
tar -tzf "$PKG" | head -20                          # 确认目录结构与可执行文件位置
sudo tar -xzf "$PKG" -C /opt/kunpeng-migration
TC=$(find /opt/kunpeng-migration -maxdepth 3 -name tiancheng -type f | head -1)
file "$TC"                                          # 期望 ELF 64-bit LSB executable, ARM aarch64
"$TC" --version                                     # 能跑出版本才算可用
R="python3 -B $SKILL_DIR/scripts/tool_registry.py"
$R register --key tiancheng --path "$TC"
python3 -B "$SKILL_DIR/scripts/tiancheng_vectorize.py" check-env --work-dir "$WORK_DIR"
```

`check-env` 报出 `binary` 与 `version` 后重跑阶段 1 预检（`--stage-reports 1`），`env_tiancheng` 才会消失。压缩包本身不要放进工作副本：它是外部工具，不是迁移补丁的一部分。

## 2. 定制 LLVM19（`--go-frame`）与 `asm2arm_tool`

**内部源码仓，无公开地址。** `asm2arm_build.py setup` 需要 `--asm2arm-repo` 与 `--custom-llvm-url`（或先登记 `asm2arm_repo`、`custom_llvm_url`、`custom_llvm_branch`），缺任一项直接报错。

```bash
python3 -B "$SKILL_DIR/scripts/asm2arm_build.py" setup --prefix /opt/kunpeng-migration --work-dir "$WORK_DIR" \
  --asm2arm-repo <内部仓库地址> --custom-llvm-url <内部仓库地址> --custom-llvm-branch <分支>
python3 -B "$SKILL_DIR/scripts/asm2arm_build.py" check-env --work-dir "$WORK_DIR"
```

- `setup` 前置校验 `git`、`cmake >= 3.16`、`g++`/`clang++`、`make`/`ninja`，缺项会一次报全；源码构建另需约 20 GB 临时空间。
- 构建按分支 `--depth=1` 克隆，分支会移动。`setup` 把实际 commit 写进登记表 `custom_llvm_commit` 与 `asm2arm_commit`，复现或排查问题以这两个 commit 为准；交付报告里带上它们。
- 已有可用工具链时不要重新构建：`check-env` 返回 `ready: true` 直接用。

## 3. 查找顺序

| 工具 | 依次查找 |
| :--- | :--- |
| 天秤 | 命令行参数 → `TIANCHENG_BIN` → 登记表 `tiancheng` → `/opt/kunpeng-migration`、`/opt` 下的 `tiancheng*/tiancheng` 与 `tiancheng*/*/tiancheng` → `PATH` |
| 定制 LLVM19、`asm2arm_tool`、`link.ld` | 命令行参数 → `build/asm2arm_toolchain.json` → 登记表 → 环境变量 → `$WORK_DIR/build` → `/opt/kunpeng-migration` 固定路径 → `PATH`（clang 须过 `--go-frame` 探测） |

## 4. 约定与正反例

- 正例：天秤包先 `sha256sum` 留档、`file` 核对架构、`--version` 确认可跑，再登记并重跑预检。
- 正例：定制 LLVM19 构建后从登记表读出 `custom_llvm_commit`，写进交付报告。
- 反例：从网盘或论坛找一个同名 `tiancheng` 二进制直接登记。
- 反例：把内部工具包装进 `$WORK_DIR/source`，导出补丁时混进迁移补丁。

## 5. 异常

| 现象 | 处理 |
| :--- | :--- |
| `tiancheng_vectorize.py` 返回 `tool_missing`（退出码 2） | 可选工具，不阻断；按手写 NEON/SVE 路线继续，或补装后重跑 |
| `check-env` 报 `ready: false` | 看 `missing` 列表：缺 `custom_llvm_clang` / `asm2arm_tool` / `link_ld` 时按第 2 节补齐 |
| `setup` 报缺 `cmake >= 3.16` 或 C++ 编译器 | 先装齐再重试，不要绕过校验手工编译 |
| 内部仓库不可达 | 停止自动重试，向用户索取可访问的仓库地址或预构建目录 |
