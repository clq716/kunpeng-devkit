# JDK、Ghidra 与天秤的安装登记

> 适用场景：阶段 1 报 `env_ghidra` 或 `env_tiancheng` 待确认项，用户选择「安装并登记」或「提供已有路径」时读取。Go、定制 LLVM19 与 DevKit 的安装见 [build-tools-reference.md](build-tools-reference.md) 与 [devkit-download.md](devkit-download.md)。

预检在存在可迁移 `.s` 且反编译链路未就绪时生成待确认项；用户确认跳过时不得安装，也不得在阶段 4 假装工具可用。

## 1. 先定版本，再下载

Ghidra 的资产名带构建日期，且不同版本要求不同 JDK，JDK 下限与反编译器平台都要按版本确认。已核实的两个版本：

| 版本 | 资产 | SHA-256 | 最低 JDK | 包内原生反编译器 |
| :--- | :--- | :--- | :--- | :--- |
| 11.4 | `ghidra_11.4_PUBLIC_20250620.zip` | `8b2902bb3166901bc6297a06892eee077c08605be65abfe73ce7aaaafb651632` | 21 | `linux_x86_64`、`mac_arm_64`、`mac_x86_64`、`win_x86_64` |
| 12.2 | `ghidra_12.2_PUBLIC_20261016.zip` | `2c2cd776db3c1f6a097ba418922378ac3649cadd5e844a6f5f088ae628a7be67` | 25 | `linux_x86_64`、`win_x86_64` |

换版本时用 release 页面或 API 核对资产名与 SHA-256，不要凭版本号拼文件名：

```bash
curl -s https://api.github.com/repos/NationalSecurityAgency/ghidra/releases/tags/Ghidra_12.2_build \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print([a["name"] for a in d["assets"]]); print(d["body"])'
```

## 2. 鲲鹏 ARM64 上的限制

公开发行包**不含 `linux_arm_64` 反编译器**（11.4 与 12.2 均已核对；`buildNatives.gradle` 里的 `linux_arm_64` 目标没有进公开包）。`analyzeHeadless` 是 Java，可以在 ARM64 上启动，但反编译由原生 `decompile` 进程完成，因此：

- 只有 x86_64 反编译器时，aarch64 主机必须装 `qemu-x86_64` 并注册 `binfmt_misc`，让 x86_64 的 `decompile` 透明执行；
- 没有仿真环境时 Ghidra 无法产出伪 C，阶段 3 应选「确认跳过」，阶段 4 基于 `*_briefs.md` 手写 C。

预检的 `host.tools.ghidra_decompiler.status` 只有 `native` 才算就绪；`foreign` 会连同已安装平台一起报进 `env_ghidra`。

## 3. 下载、解压与登记

```bash
GHIDRA_TAG=Ghidra_11.4_build
GHIDRA_ASSET=ghidra_11.4_PUBLIC_20250620.zip
GHIDRA_SHA256=8b2902bb3166901bc6297a06892eee077c08605be65abfe73ce7aaaafb651632
# 国内网络直连 github.com 常不可达，必要时加 https://ghfast.top/ 或 https://gh-proxy.com/ 前缀
wget "https://github.com/NationalSecurityAgency/ghidra/releases/download/${GHIDRA_TAG}/${GHIDRA_ASSET}" -O /tmp/ghidra.zip
echo "${GHIDRA_SHA256}  /tmp/ghidra.zip" | sha256sum -c -        # 校验和不过就换包，不要继续
sudo mkdir -p /opt/kunpeng-migration && sudo unzip -q /tmp/ghidra.zip -d /opt/kunpeng-migration

# JDK：装该版本要求的版本（11.4 用 21，12.2 用 25），CentOS/RHEL 与 Ubuntu/Debian 包名不同
sudo yum install -y java-21-openjdk-devel        # 或 apt-get install -y openjdk-21-jdk

R="python3 -B $SKILL_DIR/scripts/tool_registry.py"
$R register --key java --path /usr/lib/jvm/java-21-openjdk
$R register --key ghidra_headless --path /opt/kunpeng-migration/ghidra_11.4_PUBLIC
$R list
```

发行包解压后可能多一层目录，预检与 `amd64_ghidra_decompile.py` 都会扫两层，不需要手工挪动。

## 4. 验证

```bash
python3 -B "$SKILL_DIR/scripts/host_tool_discovery.py" --manifest /opt/kunpeng-migration/manifest.json
```

`ready: true` 才算就绪。`missing` 的含义：

| 值 | 处理 |
| :--- | :--- |
| `java` / `java_version_lt_<N>` | 装该 Ghidra 版本要求的 JDK（`<N>` 取自包内 `Ghidra/application.properties` 的 `application.java.min`）并登记 |
| `ghidra_headless` | 解压发行包并登记 `ghidra_headless` |
| `decompiler_foreign` | 包内反编译器与主机架构不匹配：装 `qemu-x86_64` 并注册 `binfmt_misc`（就绪后 `decompiler.status` 变 `emulated`），或在 x86_64 主机执行反编译后回传，或确认跳过 |
| `decompiler_missing` | 包内没有反编译器，换官方发行包 |

登记后必须重跑阶段 1 预检（`--stage-reports 1`）刷新 `preflight.json`，否则 `state_manager.py confirm` 仍会因未就绪而阻断。

## 5. 天秤 `tiancheng`

内部压缩包 `tiancheng-x.x.x-Linux-Kunpeng.tar.gz`（自带 Clang，与定制 LLVM19 相互独立）。解压到 `/opt/kunpeng-migration/` 后登记，版本号以实际拿到的包为准，不要写「最新版」：

```bash
sudo tar -xzf tiancheng-x.x.x-Linux-Kunpeng.tar.gz -C /opt/kunpeng-migration
file /opt/kunpeng-migration/tiancheng/tiancheng          # 期望 ARM aarch64
$R register --key tiancheng --path /opt/kunpeng-migration/tiancheng/tiancheng
python3 -B "$SKILL_DIR/scripts/tiancheng_vectorize.py" check-env --work-dir "$WORK_DIR"
```

## 6. 约定与正反例

- 正例：按上表钉死资产与 SHA-256，装完跑 `host_tool_discovery.py` 看到 `ready: true` 再进阶段 4。
- 反例：凭版本号拼 `ghidra_11.4_PUBLIC_linux_x86_64.zip`（该文件不存在，下载 404）。
- 反例：在 aarch64 上装完 Ghidra 就认为能反编译；`analyzeHeadless` 能跑不代表原生 `decompile` 能跑。
- 反例：阶段 3 选「确认跳过」后仍去下载 Ghidra，或在阶段 4 假装反编译结果来自 Ghidra。

各工具的查找顺序见 [tool-registry.md](tool-registry.md) 第 3 节。

## 7. 异常

| 现象 | 处理 |
| :--- | :--- |
| `tool_registry.py` 退出码 2（`NOT_WRITABLE`） | 请管理员执行一次，或用 `--manifest` 指向可写文件后交管理员合并 |
| `amd64_ghidra_decompile.py` 返回 `tool_missing`（退出码 2） | 脚本先查环境再编译，不留无用 ELF；按 `missing` 列表补装登记后重跑 |
| 登记后预检仍报缺失 | `tool_registry.py list` 确认该键为 `ok` 且路径可执行，再重跑阶段 1 |
| 机器上有多份 JDK | 保留登记的一份；其余列清单交用户确认，未经确认不删除 |
