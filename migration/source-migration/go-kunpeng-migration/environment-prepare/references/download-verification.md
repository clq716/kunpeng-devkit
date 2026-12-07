# 下载项的版本、架构与校验

> 适用场景：任何要下载安装的工具（Go、Bazel、Blade、DevKit CLI、JDK、Ghidra、天秤、benchstat、定制 LLVM19 源码）动手前先读本页。工具登记与查找顺序见 [tool-registry.md](tool-registry.md)。

凭版本号拼资产名、或写「最新版」，问题会在下载或运行阶段才暴露：资产名 404、架构不匹配装完不能跑、JDK 版本低于工具要求。每一项下载都要先定死三件事。

## 1. 版本与资产名

资产名常带构建日期或平台后缀，不能凭版本号推。用 release 页面或 API 取真实文件名与校验和：

```bash
curl -s https://api.github.com/repos/<owner>/<repo>/releases/tags/<tag> \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print([a["name"] for a in d["assets"]]); print(d["body"])'
```

- Ghidra 11.4 的资产是 `ghidra_11.4_PUBLIC_20250620.zip`，没有 `..._linux_x86_64.zip` 这种按平台拆分的文件。
- Bazel 只有部分版本提供 `bazel-<ver>-linux-arm64`（4.0.0、6.0.0 有，0.24.1 没有）。
- 内部包（如天秤、定制 LLVM19 与 `asm2arm_tool`）没有公开下载地址，以实际拿到的文件名为准，写清版本号并留 `sha256sum`，流程见 [internal-tools-install.md](internal-tools-install.md)。

## 2. 架构

下载后先核对能不能在本机执行，再谈安装：

```bash
uname -m                                  # 主机架构
file <解压出的可执行文件>                   # 期望 ELF 64-bit LSB executable, ARM aarch64 或 x86-64
```

- 架构不匹配时不要试图「先装上再说」：Java 写的启动器能跑，不代表同包里的原生组件能跑（Ghidra 的 `analyzeHeadless` 与原生 `decompile` 就是这种情况）。
- x86 主机交叉编译 arm64 需要另装 `aarch64-linux-gnu-gcc`，不是装 arm64 的 Go 包。

## 3. 校验与功能

```bash
echo "<sha256>  <包>" | sha256sum -c -    # 有官方校验和时必须校验，不过就换包
<工具> --version                          # 装完跑真实命令，不只看文件存在
```

预检脚本只认「探测通过」的结果：阶段 1 的 `preflight.json` 会记录架构与版本判定，安装登记后必须重跑 `preflight_scan.py --stage-reports 1` 刷新，否则 `state_manager.py confirm` 仍按旧结论阻断。

## 4. 正反例

- 正例：先查资产名与 SHA-256，下载后 `file` 核对架构，`--version` 确认可用，再登记并重跑预检。
- 反例：凭版本号拼 URL，下载 404 后改用「最新」链接，版本与预期不同却继续往下走。
- 反例：在 aarch64 上装完 Ghidra 就认为能反编译；预检的 `ghidra_decompiler.status` 会给出 `foreign` 或 `missing`。
- 反例：用 `@latest` 安装 `benchstat`：`golang/perf` 没有 tag，两次安装可能拿到不同代码，必须钉 commit。
