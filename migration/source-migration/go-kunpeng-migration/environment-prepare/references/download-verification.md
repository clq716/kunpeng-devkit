# 下载项的版本、架构与校验

> 适用场景：阶段 1 的 `tool_installer.py` 按本页三项要求执行；手动补装工具、或增改 [tool-sources.json](../assets/tool-sources.json) 的版本与资产名前先读本页。工具登记与查找顺序见 [tool-registry.md](tool-registry.md)。

凭版本号拼资产名、或写「最新版」，问题会在下载或运行阶段才暴露：资产名 404、架构不匹配装完不能跑。每一项下载都要先定死三件事。

## 1. 版本与资产名

资产名常带构建日期或平台后缀，不能凭版本号推。用 release 页面或 API 取真实文件名与校验和：

```bash
curl -s https://api.github.com/repos/<owner>/<repo>/releases/tags/<tag> \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print([a["name"] for a in d["assets"]]); print(d["body"])'
```

- 常规 Plan 9 迁移直接通过发行版包管理器安装系统 Clang（如 `apt install clang`）即可。
- Bazel 只有部分版本提供 `bazel-<ver>-linux-arm64`（4.0.0、6.0.0 有，0.24.1 没有）。
- 若项目包含 Sonic Native 专有工具链，版本号与校验和按实际内部源码包核对，见 [native-loader-migration.md](../../source-migration-scan/references/native-loader-migration.md)。

## 2. 架构

下载后先核对能不能在本机执行，再谈安装：

```bash
uname -m                                  # 主机架构
file <解压出的可执行文件>                   # 期望 ELF 64-bit LSB executable, ARM aarch64 或 x86-64
```

- 架构不匹配时不要试图「先装上再说」：确保核心可执行产物与主机架构一致（如 `aarch64` 或 `x86-64` 交叉场景）。
- x86 主机交叉编译 arm64 需要另装 `aarch64-linux-gnu-gcc`，不是装 arm64 的 Go 包。

## 3. 校验与功能

```bash
echo "<sha256>  <包>" | sha256sum -c -    # 有官方校验和时必须校验，不过就换包
<工具> --version                          # 装完跑真实命令，不只看文件存在
```

预检脚本只认「探测通过」的结果：阶段 1 的 `preflight.json` 会记录架构与版本判定。`tool_installer.py` 安装并登记后必须重跑 `preflight_scan.py --stage-reports 1` 刷新，否则 `state_manager.py confirm` 仍按旧结论阻断。

安装脚本的固定顺序：按 `tool-sources.json` 的版本与资产名下载（Go 的版本取自 `go.mod`） → 有校验和就核对（`sha256` 字段或随资产发布的 `.sha256`）→ `file` 核对架构 → 跑真实命令验证 → 登记 `manifest.json`。任一步失败即写进 `tool_install_report.json` 并转成阶段 1 待确认项，不静默跳过。

## 4. 正反例

- 正例：先查资产名与 SHA-256，下载后 `file` 核对架构，`--version` 确认可用，再登记并重跑预检。
- 反例：凭版本号拼 URL，下载 404 后改用「最新」链接，版本与预期不同却继续往下走。
- 反例：只看安装包名就跳过架构核对，装完后才在运行期报错 `Exec format error`。
- 反例：用 `@latest` 安装 `benchstat`：`golang/perf` 没有 tag，两次安装可能拿到不同代码，必须钉 commit。
