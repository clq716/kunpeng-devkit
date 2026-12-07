# JDK、Ghidra 与天秤的安装登记

> 适用场景：阶段 1 报 `env_ghidra` 或 `env_tiancheng` 待确认项，用户选择「安装并登记」或「提供已有路径」时读取。Go、定制 LLVM19 与 DevKit 的安装见 [build-tools-reference.md](build-tools-reference.md) 与 [devkit-download.md](devkit-download.md)。

预检在存在可迁移 `.s` 且工具未就绪时生成待确认项；用户确认跳过时不得安装，也不得在阶段 4 假装工具可用。

## 1. 版本与架构要求

| 工具 | 要求 | 验证命令 |
| :--- | :--- | :--- |
| OpenJDK | 17 或 21（Ghidra 11.x 推荐），需与主机架构一致：`linux/arm64` 或 `linux/x86_64` | `java -version` |
| Ghidra | 官方发行包 11.x，Java 实现可跨架构运行在鲲鹏 ARM64 | `<ghidra>/support/analyzeHeadless` |
| 天秤 `tiancheng` | 内部压缩包 `tiancheng-x.x.x-Linux-Kunpeng.tar.gz`，自带 Clang，与定制 LLVM19 相互独立 | `tiancheng_vectorize.py check-env --work-dir "$WORK_DIR"` |

## 2. 下载与解压

国内网络直连 `github.com` 常不可达，GitHub Releases 在官方链接前加 `https://ghfast.top/` 或 `https://gh-proxy.com/`（失效时切换）；JDK 优先用发行版包管理器或国内镜像。

```bash
# OpenJDK（CentOS/RHEL 与 Ubuntu/Debian 包名不同；也可解压官方 tar.gz 到 /opt/kunpeng-migration/jdk-21）
sudo yum install -y java-21-openjdk-devel        # 或 apt-get install -y openjdk-21-jdk
# Ghidra
GHIDRA_VER=11.4_PUBLIC
wget "https://ghfast.top/https://github.com/NationalSecurityAgency/ghidra/releases/download/Ghidra_${GHIDRA_VER}_build/ghidra_${GHIDRA_VER}_linux_x86_64.zip" -O /tmp/ghidra.zip
sudo mkdir -p /opt/kunpeng-migration && sudo unzip -q /tmp/ghidra.zip -d /opt/kunpeng-migration
# 天秤
sudo tar -xzf tiancheng-x.x.x-Linux-Kunpeng.tar.gz -C /opt/kunpeng-migration
```

Ghidra 发行包解压后可能多一层目录（`ghidra_11.4_PUBLIC/ghidra_11.4_PUBLIC/support/analyzeHeadless`）；预检与 `amd64_ghidra_decompile.py` 都会扫两层目录，不需要手工挪动。

## 3. 登记与验证

```bash
R="python3 -B $SKILL_DIR/scripts/tool_registry.py"
$R register --key java --path /opt/kunpeng-migration/jdk-21
$R register --key ghidra_headless --path /opt/kunpeng-migration/ghidra_11.4_PUBLIC
$R register --key tiancheng --path /opt/kunpeng-migration/tiancheng/tiancheng
$R list
python3 -B "$SKILL_DIR/scripts/host_tool_discovery.py" --manifest /opt/kunpeng-migration/manifest.json
```

`host_tool_discovery.py` 输出 `ready: true` 才算就绪；`missing` 里出现 `java_version_lt_17` 说明机器上只有低于 17 的 JDK，需要另装一个并登记。

## 4. 查找顺序

| 工具 | 依次查找 |
| :--- | :--- |
| JDK | 登记表 `java` → `JAVA_HOME` → `/opt/kunpeng-migration/jdk*`、`/opt/jdk*`、`/usr/lib/jvm/*` → `PATH`；逐个探测版本，取满足 `>= 17` 的最高版本 |
| Ghidra | 登记表 `ghidra_headless` → `GHIDRA_INSTALL_DIR` → `/opt/kunpeng-migration`、`/opt` 下的 `ghidra*/support/analyzeHeadless` 与 `ghidra*/*/support/analyzeHeadless` → `PATH` |
| 天秤 | 命令行参数 → `TIANCHENG_BIN` → 登记表 `tiancheng` → `/opt/kunpeng-migration`、`/opt` 下的 `tiancheng*/tiancheng` 与 `tiancheng*/*/tiancheng` → `PATH` |

## 5. 约定与正反例

- 登记后必须重跑阶段 1 预检（`--stage-reports 1`）刷新 `preflight.json`，否则 `state_manager.py confirm` 仍会因工具未就绪而阻断。
- 正例：`host_tool_discovery.py` 报 `ready: true` 后，阶段 4 直接跑 `amd64_ghidra_decompile.py --symbol <SYM>`。
- 反例：把 JDK 8 留在 `PATH` 最前面并指望脚本自己找到 `/opt/kunpeng-migration/jdk-21`；预检会逐个探测并选中 17+，但 `java` 命令本身仍是旧版，手工排查时容易看错。
- 反例：阶段 3 选择「确认跳过」后仍去下载 Ghidra，或在阶段 4 假装反编译结果来自 Ghidra。

## 6. 异常

| 现象 | 处理 |
| :--- | :--- |
| `tool_registry.py` 退出码 2（`NOT_WRITABLE`） | 请管理员执行一次，或用 `--manifest` 指向可写文件后交管理员合并 |
| `amd64_ghidra_decompile.py` 返回 `tool_missing`（退出码 2） | 脚本已先查环境再编译，不会留下无用的 amd64 ELF；按 `missing` 列表补装并登记后重跑 |
| 登记后预检仍报缺失 | 运行 `tool_registry.py list` 确认该键为 `ok` 且路径可执行，再重跑阶段 1 |
| 机器上有多份 JDK | 保留登记的一份；其余列清单交用户确认，未经确认不删除 |
