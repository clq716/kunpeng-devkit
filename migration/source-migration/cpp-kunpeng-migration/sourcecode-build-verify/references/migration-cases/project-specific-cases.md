# 项目特有案例库（P 系列）— 脱敏样例

| ID | 起始行 | 摘要 |
|----|--------|------|
| P-01 | 18 | ARM 部署流水线适配 |
| P-02 | 58 | 构建文件（`BUILD`）中 x86 预编译依赖与硬编码绝对路径（`<lib>_x86`、`/path/to/...`）适配 ARM |
| P-03 | 125 | 构建脚本无条件 `source` x86 工具链环境脚本（如 `/opt/x86-toolchain/enable`）在 ARM 路径不存在 |
| P-04 | 176 | CMake `ExternalProject_Add` 子构建未透传 ARM 编译标志与 `-D_GLIBCXX_USE_CXX11_ABI=0` |
| P-05 | 251 | Bazel 双 `WORKSPACE` 架构隔离（`WORKSPACE_arm`/`WORKSPACE_x86`）与 `patch_cmds` 脚本缺失 ARM 分支 |
| P-06 | 336 | Bazel `BUILD` 中 `linkopts` 硬编码 `-l<库名>` 在 ARM 环境找不到库，改为 `deps` 规则引用 |
| P-07 | 403 | 第三方库无 ARM 预编译包，源码编译后以 Bazel `new_local_repository` 指向本地 `install/` 目录 |
| P-08 | 465 | 第三方依赖 Git tag 含 x86 不兼容代码，在 `WORKSPACE_arm` 改用已验证的 ARM 兼容 commit |
| P-09 | 518 | 项目自带预编译 `.so` 与系统库目录同名 `.so` 共存导致链接器误选系统库 |
| P-10 | 585 | 静态库循环依赖导致链接报 `undefined reference`，使用 `-Wl,--start-group`/`--end-group` 链接组解决 |

---

### P-01：ARM 部署流水线适配（manifest、脚本、so 库路径）

**错误现象：**
```
运行时错误：部署到 ARM 机器后找不到动态库
./<可执行文件>: error while loading shared libraries: lib<库名>.so: cannot open shared object file
```

**根因分析：**
项目部署流水线（manifest 文件、部署脚本、so 库打包路径）仅适配了 x86 路径。ARM 环境下需要：1) manifest 中添加 ARM 依赖声明；2) 部署脚本中添加架构检测和 ARM so 库路径；3) 将 ARM 版 so 库打包到正确位置。

**修复方法：**

修改前：
```yaml
# manifest 中仅有 x86 so 库
- <x86-so-目录>/*.so
```

修改后：
```yaml
# manifest 中添加 ARM so 库
- <x86-so-目录>/*.so
- <arm-so-目录>/*.so
```

**适用场景：**
项目部署流水线需要同时支持 x86 和 ARM 架构

**验证方式：**
```bash
ldd <可执行文件> | grep "not found"
# 应无输出
```

**扫描规则：**
（P 系列不填写扫描规则）

---

### P-02：构建文件（`BUILD`）中 x86 预编译依赖与硬编码绝对路径（`<lib>_x86`、`/path/to/...`）适配 ARM

**错误现象：**
```
fatal error: thirdparty/<库名>/x86/include/<库名>.h: No such file or directory
# 或硬编码宿主机绝对路径：
fatal error: /path/to/thirdparty/include/<库名>.h: No such file or directory
# 或引用了 x86 预编译库目标：
/usr/bin/ld: ./lib/lib<库名>.a: error adding symbols: file in wrong format
```

**根因分析：**
项目历史 `BUILD` 配置中直接写死了 `x86` 目录后缀（如 `//thirdparty/<库名>/<库名>_x86:<库名>`、`thirdparty/<库名>/x86/include`）或原构建机绝对路径（`/path/to/...`），在 ARM 构建机上对应路径不存在或指向错误架构的二进制库。

**快速排查：**
```bash
grep -rnE "(_x86|/x86/|/home/|/data/|/opt/)" --include="BUILD" .
```

**修复方法：**

修改前（硬编码 x86 目标、x86 头文件路径及绝对路径）：
```python
cc_library(
    name = "<库名>",
    includes = [
        "/path/to/thirdparty/<库名>/include",
        "thirdparty/<库名>/x86/include",
    ],
    deps = [
        "//thirdparty/<库名>/<库名>_x86:<库名>",
    ],
)
```

修改后（改用相对路径，并按架构区分 ARM 依赖）：
```python
# Bazel 使用 select() 实现双架构共存
cc_library(
    name = "<库名>",
    includes = ["thirdparty/<库名>/include"],
    deps = select({
        "//platforms:is_aarch64": ["//thirdparty/<库名>/<库名>_arm:<库名>"],
        "//conditions:default": ["//thirdparty/<库名>/<库名>_x86:<库名>"],
    }),
)
```
若构建系统不支持 `select()` 条件选择，在 ARM 分支将头文件导出路径与 `deps` 切换为相对路径及 `_arm` 目标：
```python
cc_library(
    name = "<库名>",
    export_incs = ["thirdparty/<库名>/arm/include"],
    deps = ["//thirdparty/<库名>/<库名>_arm:<库名>"],
)
```

**适用场景：**
使用 Bazel 或同类 `BUILD` 体系的多模块 C/C++ 项目，历史构建配置存在 x86 目录硬编码或宿主机绝对路径。

**验证方式：**
```bash
grep -rnE "(_x86|/x86/|/path/to/)" --include="BUILD" .
# 确认硬编码路径已清理，且目标在 ARM 上编译链接通过
```

---

### P-03：构建脚本无条件 `source` x86 工具链环境脚本（如 `/opt/x86-toolchain/enable`）在 ARM 路径不存在

**错误现象：**
```
bash: /opt/x86-toolchain/enable: No such file or directory
# 若脚本启用了 set -e，构建立即中断，后续 CC/CXX 等环境变量未设置
```

**根因分析：**
x86 老旧发行版构建环境常通过自定义路径或 SCL 工具集脚本（如 `/opt/<x86-toolchain>/enable`）切换高版本 GCC，而 ARM64 环境下不存在该 x86 工具集目录（系统默认 GCC 版本通常已满足要求）。构建入口脚本无条件 `source` 或写死 x86 编译器绝对路径会在 ARM 上直接中断。

**快速排查：**
```bash
grep -rnE "source\s+/opt/|toolchain.*enable|x86.*enable" --include="*.sh" --include="Makefile" .
```

**修复方法：**

修改前（`build.sh` 无条件加载 x86 工具链脚本并写死编译器路径）：
```bash
set -e
source /opt/x86-toolchain/enable
export CXX=/opt/x86-toolchain/bin/g++
```

修改后（按 `uname -m` 架构条件化，ARM 直接使用系统默认 GCC）：
```bash
set -e
if [ "$(uname -m)" = "aarch64" ]; then
    export CC=gcc
    export CXX=g++
else
    if [ -f /opt/x86-toolchain/enable ]; then
        source /opt/x86-toolchain/enable
    fi
    export CXX=/opt/x86-toolchain/bin/g++
fi
```

**适用场景：**
从老旧 x86 构建环境迁移到 ARM64 Linux 时，构建入口脚本硬编码了仅在 x86 机器存在的工具链初始化脚本路径。

**验证方式：**
```bash
uname -m  # 确认输出 aarch64
bash -n build.sh && bash build.sh
# 确认无 No such file or directory 报错，且 CXX 指向系统可用 g++
```

---

### P-04：CMake `ExternalProject_Add` 子构建未透传 ARM 编译标志与 `-D_GLIBCXX_USE_CXX11_ABI=0`

**错误现象：**
```
# 现象一：子项目未继承父项目 ABI=0 或 -fsigned-char，链接时报符号不匹配
undefined reference to `google::protobuf::...[abi:cxx11]...'
undefined reference to `<dep>::<Symbol>[abi:cxx11](...)'

# 现象二：INSTALL_COMMAND 用 && 串联多条命令时 CMake 解析报错
CMake Error: Error parsing arguments for ExternalProject_Add
Unknown argument: &&
```

**根因分析：**
1. CMake `ExternalProject_Add` 会拉起独立的外部子构建进程，**不会自动继承**父项目的 `CMAKE_CXX_FLAGS`（如 `-D_GLIBCXX_USE_CXX11_ABI=0`、`-fsigned-char`）；同时，如果 `CMAKE_ARGS` 中 `-DCMAKE_CXX_FLAGS=...` 包含空格而未指定 `:STRING=` 类型限定符，CMake 会按空格拆分导致标志丢失。
2. `ExternalProject_Add` 的 `INSTALL_COMMAND` 不走 shell 串联语法，不能直接写 `&&`，必须使用多个 `COMMAND` 关键字分段。

**快速排查：**
```bash
grep -n -A 20 "ExternalProject_Add" CMakeLists.txt
# 检查是否缺少 :STRING= 标志透传，以及是否误用了 && 串联 INSTALL_COMMAND
```

**修复方法：**

修改前（未透传 ABI/ARM 标志，且 `INSTALL_COMMAND` 误用 `&&`）：
```cmake
ExternalProject_Add(project_<dep>
    SOURCE_DIR ${CMAKE_SOURCE_DIR}/deps/<dep>
    BINARY_DIR ${CMAKE_BINARY_DIR}/deps/<dep>-build
    CMAKE_ARGS
        -DCMAKE_CXX_FLAGS=-fPIC
    INSTALL_COMMAND mkdir -p ${DEP_INSTALL_DIR}/lib && cp lib<dep>.a ${DEP_INSTALL_DIR}/lib/
)
```

修改后（用变量 + `:STRING=` 完整透传标志，多命令改用 `COMMAND` 关键字）：
```cmake
set(DEP_CXX_FLAGS "-fPIC -D_GLIBCXX_USE_CXX11_ABI=0")
if (CMAKE_SYSTEM_PROCESSOR MATCHES "aarch64|arm64|ARM64|armv8")
    set(DEP_CXX_FLAGS "${DEP_CXX_FLAGS} -fsigned-char -Wno-class-memaccess")
endif()

ExternalProject_Add(project_<dep>
    SOURCE_DIR ${CMAKE_SOURCE_DIR}/deps/<dep>
    BINARY_DIR ${CMAKE_BINARY_DIR}/deps/<dep>-build
    INSTALL_DIR ${DEP_INSTALL_DIR}
    CMAKE_ARGS
        -DCMAKE_INSTALL_PREFIX:PATH=${DEP_INSTALL_DIR}
        -DCMAKE_BUILD_TYPE:STRING=Release
        -DCMAKE_CXX_FLAGS:STRING=${DEP_CXX_FLAGS}
        -DCMAKE_C_FLAGS:STRING=${DEP_CXX_FLAGS}
        -DBUILD_SHARED_LIBS:BOOL=OFF
    INSTALL_COMMAND
        ${CMAKE_COMMAND} -E make_directory ${DEP_INSTALL_DIR}/lib
        COMMAND ${CMAKE_COMMAND} -E copy
            ${CMAKE_BINARY_DIR}/deps/<dep>-build/lib<dep>.a
            ${DEP_INSTALL_DIR}/lib/lib<dep>.a
)
```

> **附带注意**：若 ARM 环境下 CMake 中使用 `gtest_discover_tests(...)` 在配置/构建阶段执行测试二进制触发超时或初始化挂死，可临时改用 `add_test(NAME <name> COMMAND <test_bin>)` 静态注册。

**适用场景：**
在 ARM 上通过 CMake `ExternalProject_Add` 从源码编译第三方依赖（如常见开源 RPC、序列化或存储库）且需要全局统一 ABI=0 或 ARM 特定编译选项的项目。

**验证方式：**
```bash
cmake -B build . && cmake --build build
# 验证子构建产物的 ABI 符号与主项目一致（ABI=0 时应输出 0）
nm build/deps/<dep>-build/lib<dep>.a | grep -c "__cxx11"
```

---

### P-05：Bazel 双 `WORKSPACE` 架构隔离（`WORKSPACE_arm`/`WORKSPACE_x86`）与 `patch_cmds` 脚本缺失 ARM 分支

**错误现象：**
```
# 现象一：单一 WORKSPACE 无法同时维护差异巨大的 x86/ARM 外部制品 URL 与校验和，拉取到 x86 预编译包导致链接失败
# 现象二：外部仓库 patch_cmds 执行脚本缺少 ARM 分支，残留 x86 编译标志或找不到脚本
/bin/sh: ./scripts/adapt_flags.sh: not found
cc1: error: unrecognized command-line option '-mf16c'
```

**根因分析：**
大型 Bazel 项目的 `WORKSPACE` 中包含大量外部依赖（JDK、第三方 C++ 库、工具链），x86 与 ARM 的制品 URL、版本号和 `sha256` 往往差异很大；同时部分外部仓库依赖 `patch_cmds` 脚本改写上游 `BUILD` 文件，但原脚本仅针对 x86 编写，未感知 `aarch64`。

**快速排查：**
```bash
grep -rn "patch_cmds\|http_archive\|git_repository" WORKSPACE* 2>/dev/null | head -20
```

**修复方法一（构建入口按架构选择 `WORKSPACE_arm` / `WORKSPACE_x86`）：**

修改前（单 `WORKSPACE` 写死 x86 依赖）：
```bash
# build.sh
bazel build //:target
```

修改后（提交 `WORKSPACE_x86` 与 `WORKSPACE_arm`，并将临时 `WORKSPACE` 加入 `.gitignore`）：
```bash
# build.sh
ARCH=$(uname -m)
if [ "$ARCH" = "aarch64" ]; then
    cp WORKSPACE_arm WORKSPACE
    BAZEL_ARCH_CONFIG="--config=linux_aarch64"
else
    cp WORKSPACE_x86 WORKSPACE
    BAZEL_ARCH_CONFIG="--config=linux_x86"
fi

bazel build //:target --verbose_failures $BAZEL_ARCH_CONFIG
RC=$?
rm -f WORKSPACE
exit $RC
```

**修复方法二（为 `patch_cmds` 适配脚本补充 `aarch64` 分支）：**

修改前（`scripts/adapt_flags.sh` 仅处理 x86）：
```bash
#!/bin/bash
sed -i 's/-mf16c/-march=native/g' BUILD
```

修改后（按架构条件改写，或在 `WORKSPACE_arm` 的 `git_repository` 中通过 `patch_cmds` 执行 ARM 适配脚本）：
```bash
#!/bin/bash
if [ "$(uname -m)" = "aarch64" ]; then
    sed -i 's/-mf16c//g; s/-mavx2//g; s/-mpopcnt//g; s/-march=native/-march=armv8-a/g' BUILD
else
    sed -i 's/-mf16c/-mf16c/g' BUILD
fi
```
```python
# WORKSPACE_arm 示例（需检出后打补丁的外部源码仓库）
git_repository(
    name = "<thirdparty_repo>",
    remote = "https://<git-host>/<org>/<thirdparty_repo>.git",
    commit = "<arm-compatible-commit>",
    patch_cmds = [
        "bash <arm_adapt_script>.sh",
    ],
)
```

**适用场景：**
外部依赖在 x86 与 ARM 上制品源/版本差异较大，或依赖 `patch_cmds` 修改上游 `BUILD` 文件的 Bazel 项目。

**验证方式：**
```bash
# 验证 patch 脚本执行后不再残留 x86 编译标志
bash scripts/adapt_flags.sh && grep -nE "mf16c|mavx2|mpopcnt" BUILD
# 期望：无输出
```

---

### P-06：Bazel `BUILD` 中 `linkopts` 硬编码 `-l<库名>` 在 ARM 环境找不到库，改为 `deps` 规则引用

**错误现象：**
```
/usr/bin/ld: cannot find -l<rpc_lib>
/usr/bin/ld: cannot find -l<net_lib>
/usr/bin/ld: cannot find -l<base_lib>
collect2: error: ld returned 1 exit status
```

**根因分析：**
x86 侧历史 `BUILD` 文件习惯把大量非系统库直接写在 `linkopts = ["-l<库名>"]` 中，强依赖宿主机系统库目录或全局 `LD_LIBRARY_PATH` 预装库。迁移到 ARM 隔离构建环境或 sysroot 后，系统目录不再预装这些业务/第三方库，链接器找不到 `-l<库名>`。应改为通过 Bazel `deps` 引用外部仓库 target，由 Bazel 统一管理库路径与传递依赖。

**快速排查：**
```bash
# 查找 BUILD 中除常见系统库外的 -l 硬编码链接项
grep -rn '"-l' --include="BUILD" . | grep -vE '"-l(pthread|dl|rt|m|z|uuid|gomp|stdc\+\+)"'
```

**修复方法：**

修改前（`linkopts` 硬编码非系统库）：
```python
cc_binary(
    name = "<server_bin>",
    deps = [
        "@<deps_repo>//third_party/<proto_lib>:<proto_lib>",
    ],
    linkopts = [
        "-l<rpc_lib>",
        "-l<net_lib>",
        "-l<base_lib>",
        "-lpthread",
        "-lz",
    ],
)
```

修改后（非系统库迁入 `deps`，`linkopts` 仅保留系统库）：
```python
cc_binary(
    name = "<server_bin>",
    deps = [
        "@<deps_repo>//third_party/<proto_lib>:<proto_lib>",
        "@<deps_repo>//third_party/<rpc_lib>:<rpc_lib>",
        "@<deps_repo>//third_party/<net_lib>:<net_lib>",
        "@<deps_repo>//third_party/<base_lib>:<base_lib>",
        "@<deps_repo>//third_party/<log_lib>:<log_lib>",
    ],
    linkopts = [
        "-lpthread",
        "-lz",
    ],
)
```

**适用场景：**
Bazel 项目的 `BUILD` 文件通过 `linkopts` 隐式依赖宿主机预装的业务/第三方库，迁移到干净的 ARM 构建容器或 sysroot 后报 `cannot find -l<库名>`。

**验证方式：**
```bash
bazel build //... --config=linux_aarch64 --verbose_failures 2>&1 | grep "cannot find -l"
# 期望：无输出
```

---

### P-07：第三方库无 ARM 预编译包，源码编译后以 Bazel `new_local_repository` 指向本地 `install/` 目录

**错误现象：**
```
undefined reference to `<dep>::<symbol>'
# 或 Bazel 规则找不到编译产物：
ERROR: missing input file 'external/<dep>/lib/lib<dep>.so'
```

**根因分析：**
部分第三方 C++ 库（如并发库、数值计算库等）在 x86 侧有现成预编译包，但 ARM64 无可用制品，需在 ARM 构建机上从源码编译安装。若 `WORKSPACE` 中的 `new_local_repository` 误指向了未安装的源码根目录（仅含源码，无安装后的 `include/` 与 `lib/lib<dep>.so`），会导致构建找不到库文件或链接失败。

**快速排查：**
```bash
grep -n -A 5 "new_local_repository" WORKSPACE*
# 检查 path 指向的目录下是否存在 include/ 和 lib/ 或 lib64/
```

**修复方法：**

第 1 步：在 ARM64 机器上从源码编译并安装到独立目录：
```bash
cd /path/to/<dep>-source
cmake -B build \
    -DCMAKE_INSTALL_PREFIX=/path/to/arm-deps/<dep>/install \
    -DCMAKE_BUILD_TYPE=Release
cmake --build build -j$(nproc)
cmake --install build
```

第 2 步：修改 `WORKSPACE_arm` 指向 `install` 输出目录：

修改前（指向源码目录，无编译产物）：
```python
new_local_repository(
    name = "<dep>",
    path = "/path/to/arm-deps/<dep>-source",
    build_file = "//:<dep>.BUILD",
)
```

修改后（指向 `cmake --install` 安装目录）：
```python
new_local_repository(
    name = "<dep>",
    path = "/path/to/arm-deps/<dep>/install",
    build_file = "//:<dep>.BUILD",
)
```

**适用场景：**
Bazel 项目依赖的第三方 C++ 库无现成 ARM 预编译包，需要本地源码编译后以 `new_local_repository` 接入。

**验证方式：**
```bash
ls /path/to/arm-deps/<dep>/install/include/
file /path/to/arm-deps/<dep>/install/lib*/lib<dep>.so*
# 期望：ELF 64-bit LSB shared object, ARM aarch64
```

---

### P-08：第三方依赖 Git tag 含 x86 不兼容代码，在 `WORKSPACE_arm` 改用已验证的 ARM 兼容 commit

**错误现象：**
```
# 拉取外部 git_repository 依赖并编译时报错（且修改主项目 BUILD 无法消除）：
external/<dep_name>/...: error: unrecognized command-line option '-mf16c'
# 或外部仓库源码报 x86 内联汇编 / SIMD 错误
```

**根因分析：**
项目 `WORKSPACE` 中通过 `git_repository` 锁定了某个依赖库的 `tag`（如 `<dep>_stable`），而该 tag 发布时未合并 ARM 适配提交，包含 x86 专属编译选项、SIMD 或内联汇编；依赖仓库的较新 commit 或专用 ARM 分支已修复该问题。

**快速排查：**
```bash
# 1. 从报错路径定位具体外部仓库名
bazel build //... --config=linux_aarch64 2>&1 | grep "external/" | head -5
# 2. 在 WORKSPACE 中定位该仓库的 tag/commit 声明
grep -n -A 6 'name = "<dep_name>"' WORKSPACE*
```

**修复方法：**

修改前（`WORKSPACE` 使用不含 ARM 适配的旧 tag）：
```python
git_repository(
    name = "<dep_name>",
    remote = "https://<git-host>/<org>/<dep_name>.git",
    tag = "<x86-only-stable-tag>",
)
```

修改后（`WORKSPACE_arm` 改用已验证支持 ARM 的 commit，与 x86 隔离）：
```python
git_repository(
    name = "<dep_name>",
    remote = "https://<git-host>/<org>/<dep_name>.git",
    commit = "<arm-verified-commit-hash>",
)
```

> **注意**：切换 commit 后需确认依赖对外 API 未引入破坏性变更；若仓库使用 `http_archive`，同步更新对应压缩包 URL 与 `sha256`。

**适用场景：**
Bazel（或 CMake `FetchContent`）引用源码 Git 仓库依赖，原稳定 tag 未适配 ARM 但已有可用 ARM 兼容 commit 的项目。

**验证方式：**
```bash
bazel build @<dep_name>//... --config=linux_aarch64 2>&1 | grep "error:" | head -5
# 期望：无输出
```

---

### P-09：项目自带预编译 `.so` 与系统库目录同名 `.so` 共存导致链接器误选系统库

**错误现象：**
```
/usr/bin/ld: <sys-lib-dir>/lib<dep>.so: undefined reference to `<incompatible_symbol>'
collect2: error: ld returned 1 exit status
```
项目 `thirdparty/<dep>/<dep>_arm/lib/` 中已有正确的 ARM `lib<dep>.a`，但链接器绕过了项目静态库，错误链接了构建机系统库目录下的同名 `.so`，引入不兼容的依赖符号版本。

**根因分析：**
1. GNU 链接器在同目录下同时存在 `.a` 与 `.so` 时默认优先选择 `.so`；若构建规则未严格限定搜索路径，动态库依赖传播（`DT_NEEDED`）还会触发链接器在系统库路径查找同名 `.so`。
2. ARM 构建机系统目录预装的同名动态库与项目内部依赖库（如加密/网络库）的编译版本或 ABI 不一致。

**快速排查：**
```bash
# 查看项目内与系统路径下所有同名库
ls -la thirdparty/<dep>/*/lib*/lib<dep>* /usr/local/lib/lib<dep>* /usr/lib64/lib<dep>* 2>/dev/null
# 检查实际链接命令命中的库路径
ld -verbose -l<dep> 2>&1 | grep "lib<dep>"
```

**修复方法：**

修改前（项目预编译目录同时保留 `.a` 和 `.so`，且 `BUILD` 未显式声明传递依赖）：
```python
# thirdparty/<dep>/<dep>_arm/BUILD
cc_library(
    name = "<dep>",
    export_incs = ["include"],
    prebuilt = 1,
)
```

修改后（移除/备份目录内冲突 `.so` 强制链接项目 `.a`，并在 `BUILD` 中补全依赖）：
```bash
# 备份项目预编译目录下的同名 .so，使链接器使用同目录的 .a 静态库
cd thirdparty/<dep>/<dep>_arm/lib/
for f in lib<dep>*.so*; do
    [ -e "$f" ] && mv "$f" "${f}.bak"
done
```
```python
# thirdparty/<dep>/<dep>_arm/BUILD
cc_library(
    name = "<dep>",
    export_incs = ["include"],
    prebuilt = 1,
    deps = [
        "//thirdparty/<base_dep>:<base_dep>",
    ],
)
```

（若为 CMake/Makefile 项目，也可在 `target_link_libraries` 中直接传静态库绝对路径 `${PROJECT_SOURCE_DIR}/thirdparty/<dep>/lib/lib<dep>.a`，避免 `-l<dep>` 被系统库劫持。）

**适用场景：**
ARM 构建机系统目录安装了与项目自带版本冲突的同名 `.so`（常见于网络、序列化、加密等基础库）。

**验证方式：**
```bash
# 确认最终产物不再错误依赖系统目录的同名 .so
ldd ./<可执行文件> | grep "lib<dep>"
# 期望：静态链接后无冲突系统 .so 依赖，且链接通过
```

---

### P-10：静态库循环依赖导致链接报 `undefined reference`，使用 `-Wl,--start-group`/`--end-group` 链接组解决

**错误现象：**
```
/usr/bin/ld: ./libb.a(b1.o): in function `b_helper()':
b1.cc:(.text+0x8): undefined reference to `a_helper()'
collect2: error: ld returned 1 exit status
# 对调 -la -lb 顺序后依然报错：
/usr/bin/ld: ./liba.a(a1.o): in function `a_func()':
a1.cc:(.text+0x8): undefined reference to `b_helper()'
collect2: error: ld returned 1 exit status
```
特征：用 `nm` 检查符号确实存在于某个 `.a` 中，但无论如何调整两个（或多个）静态库的链接顺序仍报 `undefined reference`。

**根因分析：**
GNU 链接器（`ld` / `ld.gold`）对静态库执行**单次从左到右线性扫描**：扫描到某个 `.a` 时只提取当前未决符号对应的 `.o` 成员。当 `liba.a` 与 `libb.a`（或 RPC 框架静态库与序列化库、TLS 库与加密基础库）存在循环依赖时，先扫描的库被跳过后不会再回头提取，导致符号未定义。ARM 环境下因静态库拆分或链接顺序与 x86 不同时更容易暴露此问题。

**快速排查：**
```bash
# 1. 确认未定义符号确实存在于目标静态库中（含 T/W 定义）
nm -C /path/to/lib<库名>.a | grep "<缺失符号名>"
# 2. 查看实际链接顺序
cat build/CMakeFiles/<target>.dir/link.txt 2>/dev/null
```

**修复方法一（CMake 使用 `-Xlinker "-(" ... -Xlinker "-)"` 包裹静态库组）：**

修改前（普通顺序链接，无法解开循环依赖）：
```cmake
target_link_libraries(<target> PRIVATE
    ${DEPS_LIB_DIR}/lib<rpc>.a
    ${DEPS_LIB_DIR}/lib<proto>.a
    -lpthread -ldl
)
```

修改后（将存在循环依赖的静态库放进链接组，动态库与系统库留在组外）：
```cmake
target_link_libraries(<target> PRIVATE
    -Xlinker "-("
    ${DEPS_LIB_DIR}/lib<rpc>.a
    ${DEPS_LIB_DIR}/lib<proto>.a
    ${DEPS_LIB_DIR}/lib<crypto_sdk>.a
    -Xlinker "-)"
    -lpthread -ldl
)
```

**修复方法二（Bazel `BUILD` / `g++` 直接链接）：**

修改前：
```python
linkopts = [
    "-l<sdk_a>",
    "-l<sdk_b>",
    "-lpthread",
]
```

修改后：
```python
linkopts = [
    "-Wl,--start-group",
    "-l<sdk_a>",
    "-l<sdk_b>",
    "-Wl,--end-group",
    "-lpthread",
]
```

> **注意**：CMake 中链接组内建议传静态库绝对路径，防止 CMake 对同名 target 自动去重破坏链接组；动态库（`.so`）放组外以避免无谓重复扫描开销。

**适用场景：**
静态链接多个互相引用的基础库或 RPC/TLS 框架组合时，在 ARM 链接阶段报已存在符号未定义。

**验证方式：**
```bash
# 直接测试链接组语法可解开循环依赖
g++ main.cc -L. -Wl,--start-group -la -lb -Wl,--end-group -o /tmp/test_group && /tmp/test_group
```

---
