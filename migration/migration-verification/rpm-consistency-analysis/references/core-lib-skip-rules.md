# 核心系统类库处理

本文是阶段 2 包计划（`package-plan/package-plan.md`）的详细展开，介绍跳过规则与核心类库低版本依赖的处理方式。规则均定义在 `scripts/test_registry.py`，以代码为准；仅在需要调整跳过清单、排查包被跳过/预装兼容库的原因时阅读。

## 1. 核心系统类库包本身 — 跳过（按包名前缀匹配）

若待验证的 RPM 包**本身**属于以下核心系统类库，则跳过验证（源版本包在目标系统上降级/冲突风险高，可能破坏系统）。由 `SKIP_NAME_PREFIXES` 定义，包名小写后等于前缀或以前缀开头即命中：

- **内核与引导**：`kernel`、`kernel-`、`grub2`、`grub2-`；
- **核心运行时**：`bash`、`bash-`、`glibc`、`glibc-`、`systemd`、`systemd-`、`dnf`、`dnf-`、`rpm`、`rpm-`；
- **编译器工具链与运行时**：`libgcc`、`libgcc-`、`libstdc++`、`libstdc++-`、`libgomp`、`libatomic`、`libitm`、`libtsan`、`libasan`、`liblsan`、`libubsan`；
- **加密库**：`openssl-libs`；
- **核心系统库**：`libxcrypt`、`libselinux`、`libsepol`、`libsemanage`、`elfutils-libelf`、`elfutils-libs`、`pam`、`pam-`；
- **基础系统包**：`shadow-utils`、`coreutils`、`util-linux`、`ca-certificates`、`setup`、`filesystem`、`basesystem`；
- **OS 核心包**：`openEuler-release`、`openEuler-repos`、`openEuler-gpg-keys`、`openEuler-rpm-config`、`openEuler-indexhtml` 等，定义 OS 版本/仓库/GPG 密钥，降级会破坏系统标识。

## 2. 源码包（.src.rpm）— 跳过验证

源码包不含可安装的二进制文件，需 `rpmbuild --rebuild` 编译后才能安装。编译环境复杂且耗时（需安装编译工具链 + BuildRequires），不纳入兼容性验证范围。由 `SKIP_FILENAME = [".src.rpm"]` 按文件名后缀匹配。跳过的源码包在汇总报告中列出并标注原因。

## 3. debuginfo / debugsource 包 — 跳过验证

调试符号包仅含调试符号与源码文件（安装到 `/usr/lib/debug/`），不提供可执行功能，无法做有意义的功能测试。由 `SKIP_NAME_KEYWORDS = ["debuginfo", "debugsource"]` 按包名子串匹配。跳过的调试包在汇总报告中列出并标注原因。

## 4. 依赖核心系统类库低版本的包 — 检测提示 + 预装兼容包，不跳过

若待验证的 RPM 包的 `requires` 列表中包含版本特定的核心类库依赖，**不再跳过**，而是输出提示并纳入验证计划，由 `dnf install` 在验证目标上尝试用目标 OS 高版本系统库满足依赖。常见模式（`CORE_DEP_PATTERNS`，对 `requires` 列表做子串匹配）：

- Python 3.9 / 3.10 ABI：`python(abi) = 3.9`、`libpython3.9`、`python3.9dist`、`python(abi) = 3.10`、`libpython3.10`、`python3.10dist`；
- Perl 5.34 库：`libperl.so.5.34`、`MODULE_COMPAT_5.34`；
- GCC toolset-12：`gcc-toolset-12`（版本锁定）；
- ISL 0.15：`libisl.so.15`；
- OpenSSL 1.0.x/1.1.x：`libcrypto.so.1.0.0`、`libssl.so.1.0.0`、`libcrypto.so.1.1`、`libssl.so.1.1`；
- LLVM 低版本：`libLLVM-12`、`libLLVM-15`；
- systemd 版本锁定：`libsystemd-shared-249`、`systemd = 249`、`systemd-libs = 249`、`libsystemd-shared-252`、`systemd = 252` 等；
- 内核版本锁定：`kernel = 5.10`、`kernel-tools = 5.10`、`kernel = 6.6`、`kernel-tools = 6.6`；
- libstdc++ / C++ 运行时符号：`GLIBCXX_3.4.29`、`GLIBCXX_3.4`、`CXXABI_1.3`、`libstdc++.so.6`、`libgcc_s.so.1`（目标 OS 的 gcc libstdc++ 向下兼容）。

处理流程：

1. **构建计划时提示**（`verify.py all`，`detect_core_deps()`）：输出 `[note] <包名>: 依赖核心系统类库低版本 (<具体依赖>), 将预装目标 OS 高版本系统库后验证`，每组只提示一次；
2. **安装前预装兼容包**（`get_compat_install_pkgs()`）：把匹配到的依赖模式按 `CORE_DEP_INSTALL_PKGS` 映射为目标 OS 仓库中的包名，在安装源 RPM 前先从目标 OS 的 DNF 仓库安装这些高版本系统库，输出 `[compat] <包名>: 检测到核心系统类库依赖, 将从目标 OS (<OS>) 配置的 DNF 仓库预装兼容包: <包列表>`；若编排器未传入 `compat_deps`，`remote_runner.py` 会在验证目标上自动检测并预装；
3. **安装验证**：满足依赖则继续功能测试，无法满足则报告 `install_failed`，与普通依赖处理方法一致。

`CORE_DEP_INSTALL_PKGS` 映射示例（完整表以代码为准）：

| 依赖模式 | 预装包 |
|---|---|
| `python(abi) = 3.9` / `python(abi) = 3.10` | `python3`、`python3-libs` |
| `libpython3.9` / `libpython3.10` | `python3-libs` |
| `python3.9dist` / `python3.10dist` | `python3-setuptools`、`python3-pip` |
| `libperl.so.5.34` / `MODULE_COMPAT_5.34` | `perl-libs` |
| `gcc-toolset-12` | `gcc`、`gcc-c++`、`cpp` |
| `libisl.so.15` | `isl` |
| `libcrypto.so.*` / `libssl.so.*`（1.0.x/1.1.x） | `openssl-libs` |
| `libLLVM-12` / `libLLVM-15` | `llvm-libs` |
| `libsystemd-shared-249` / `libsystemd-shared-252` / `systemd-libs = 249` | `systemd-libs` |
| `systemd = 249` / `systemd = 252` / `systemd-pam = 249` | `systemd` |
| `kernel = 5.10` / `kernel = 6.6` | （空，内核版本锁定无法从仓库安装） |
| `kernel-tools = 5.10` / `kernel-tools = 6.6` | `kernel-tools` |
| `GLIBCXX_3.4.29` / `GLIBCXX_3.4` / `CXXABI_1.3` / `libstdc++.so.6` | `libstdc++` |
| `libgcc_s.so.1` | `libgcc` |

原理：部分高版本系统库向下兼容低版本符号，故不跳过，由 `dnf install` 尝试解析依赖。

## 规则常量一览

| 常量 | 作用 | 是否跳过 |
|---|---|---|
| `SKIP_FILENAME` | `.src.rpm` 源码包 | 跳过 |
| `SKIP_NAME_KEYWORDS` | debuginfo/debugsource 调试包 | 跳过 |
| `SKIP_NAME_PREFIXES` | 核心系统类库包本身 | 跳过 |
| `CORE_DEP_PATTERNS` | 核心类库低版本依赖检测 | 仅提示 + 预装兼容包 |
| `CORE_DEP_INSTALL_PKGS` | 依赖模式 → 目标 OS 预装包名映射 | — |

跳过的包不会生成 `report_*.md` / `results_*.json`，但在汇总报告（`gen_summary.py` 生成的 `report_summary.md`）的「跳过验证清单」章节中按原因分类列出，每个包标注其跳过原因。
