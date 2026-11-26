# 按构建系统添加全局编译选项案例

> **做什么**：在 Bazel / CMake / Make 三类构建系统中为 aarch64 配置段追加或修改全局编译选项（avx2ki 链接、移除 x86 AVX 选项、基础兼容选项），保持双架构可编译。

## 输入 / 输出契约

| 方向 | 项 | 说明 |
|------|----|------|
| 输入 | `AVX_STRATEGY` | 阶段 2 用户决策（`ksl` / `neon` / `disable`） |
| 输入 | DevKit 报告 | 是否含 `INTRINSICS_LIBRARY` / `INTRINSICS` Rule 条目 |
| 输入 | 构建系统类型 | Bazel（`.bazelrc` + `BUILD`）/ CMake（`CMakeLists.txt`）/ Make（`Makefile`） |
| 输出 | 构建系统文件修改 | aarch64 配置段追加 avx2ki 链接、移除 x86 AVX 选项、添加基础兼容选项 |

## 全局编译选项对照表

| 选项 | 级别 | 触发条件 | 用途 | 不处理的失败后果 |
|------|------|---------|------|------------------|
| `-I /usr/local/ksl/include/ -L /usr/local/ksl/lib/ -lavx2ki -lm` | **Rule** | `INTRINSICS_LIBRARY`/`INTRINSICS` Rule 条目 + `AVX_STRATEGY=ksl` | 链接 avx2ki.so 动态库 | 无法使用 avx2ki.h 中的 intrinsics 兼容层，编译失败 |
| 引入 `<arm_neon.h>`（NEON 开源方案） | **Rule** | `INTRINSICS_LIBRARY`/`INTRINSICS` Rule 条目 + `AVX_STRATEGY=neon` | 使用 ARM 原生 NEON intrinsics | 无法编译 ARM SIMD 代码 |
| 移除 `-mavx` / `-mavx2` / `-mavx512f` / `-msse4.1` / `-msse4.2` / `-msse2` | **Rule** | 所有场景 | 鲲鹏平台不支持 AVX/SSE 指令集 | 编译报错，无法在鲲鹏平台构建 |
| `-fsigned-char` | Suggestion | 所有场景 | 强制 `char` 类型为有符号 | x86 默认有符号，aarch64 默认无符号，导致字符比较结果不同 |
| `-march=armv8.5-a` | Suggestion | 所有场景 | 指定目标鲲鹏架构版本 | 未指定时可能无法利用鲲鹏处理器指令集 |
| `-Werror=conversion` | Suggestion | 所有场景 | 将隐式类型转换提升为错误 | 隐式类型转换可能导致运行时行为不一致 |

> **`-march` 取值规则**：默认使用 `armv8.5-a`；若编译器版本过旧或目标硬件不支持 armv8.5-a，降级为 `armv8-a`。可用以下命令检测：
>
> ```bash
> echo | gcc -march=armv8.5-a -E -dM - 2>/dev/null | grep -q "__ARM_ARCH" \
>   && echo "支持 armv8.5-a" || echo "不支持，请降级为 armv8-a"
> ```

## MSVC → GCC/Clang 选项对照（Windows 项目迁移）

> Windows/MSVC 项目迁移到鲲鹏（Linux + GCC/Clang）时按下表映射。仅列高频项；MSVC 与 GCC 选项并非一一对应，映射后须双架构编译验证。

| MSVC 选项 | GCC/Clang 等价 | 说明 / 风险 |
|-----------|---------------|-------------|
| `/arch:AVX2`（x64） | `-march=armv8.2-a+fp16+dotprod` | AVX2 世代对应 aarch64 的 Armv8.2-A（FP16 + Dot Product）；实际取值须按目标鲲鹏 CPU 能力调整，见下方 `-march` 与 `-mcpu` 说明。MSVC ARM64 目标对应 `/arch:armv8.2`（VS 2022 17.10 起可加 `+dotprod` 等功能后缀） |
| `/O2` | `-O2` | 语义近似（`/O2` 是 MSVC 一组加速选项的组合），不保证逐项等价 |
| `/fp:fast` | `-ffast-math` | 等价映射。**风险**：打破 IEEE 754 语义（NaN/Inf 判定、有符号零、表达式重结合），数值敏感代码禁用；依赖 IEEE 754 语义的代码退回默认（对应 MSVC `/fp:precise`，GCC 无需额外选项） |
| `/MD` `/MDd` | 默认动态链接（无等价开关） | `/MD` 动态链接 MSVC CRT（MSVCRT.lib 导入库 + vcruntime DLL）；Linux 下 GCC 默认动态链接 glibc/libstdc++，部署受目标机 glibc 版本（`GLIBC_2.xx` 符号版本）约束 |
| `/MT` `/MTd` | `-static-libstdc++ -static-libgcc`（近似） | `/MT` 静态链接 CRT；全静态用 `-static`，但 glibc 静态链接存在 NSS/dlopen 等限制，不推荐 |
| `/Zi` `/Z7` | `-g` | 生成调试信息，GCC 用级别（`-g`/`-g3`）控制详细程度 |
| `/W4` | `-Wall -Wextra` | 两家警告集合不同，需按告警逐条核对 |
| `/EHsc` | 默认（无需选项） | GCC/Clang 默认启用 C++ 异常与栈展开；MSVC 必须显式 `/EHsc` |
| `/GR-` | `-fno-rtti` | 关闭 RTTI（`/GR` 为 MSVC 默认开启，GCC 默认同样开启） |

## `-march` 与 `-mcpu` 的选择（aarch64）

| 场景 | 推荐写法 | 说明 |
|------|---------|------|
| 只约束 ISA 基线（跨机型分发） | `-march=armv8.5-a`（或 `armv8-a` + `+fp16+dotprod` 等扩展） | 不含 CPU 名，只决定可发射的指令集，调度面向通用目标；与上文对照表中 `-march=armv8.5-a` 建议一致 |
| 明确单一目标机型 | `-mcpu=tsv110`（鲲鹏 920 TaiShan 核心，GCC 8+；Neoverse 系机型用 `-mcpu=neoverse-v1`，GCC 11+） | GCC 接受 CPU 名，等价于该 CPU 的全部 `-march` 扩展 + `-mtune` 调度模型，一次到位 |
| 编译机 = 运行机 | `-mcpu=native`（或 `-march=native`） | native AArch64 GNU/Linux 上可用，编译器探测主机 CPU；交叉编译时不可用 |

> **icc 选项映射**：icc 的 `-xHOST`（按编译主机最高指令集生成代码）→ GCC aarch64 用 `-mcpu=native`；icc 的 `-xCODE`（如 `-xAVX2`，锁定具体指令集世代）→ 用 `-march=armv8-a+扩展` 表达同等 ISA 约束（或 `-mcpu=<cpu>` 指定机型）。icc 已停止演进，鲲鹏侧以 GCC/Clang 为准。
>
> 与上文建议的关系：默认仍用 `-march=armv8.5-a` 这类 ISA 基线写法；仅当目标机型唯一且工具链足够新时，改用 `-mcpu=<cpu>` 获取更优调度。

## 修改案例

### 案例 1：Bazel 项目

在 `.bazelrc` 的 aarch64 配置段中添加：

```python
# .bazelrc — aarch64 配置段

# Rule（必须，仅当报告有 `INTRINSICS_LIBRARY`/`INTRINSICS` Rule 条目且 AVX_STRATEGY=ksl 时）：链接 avx2ki 动态库
# 若 AVX_STRATEGY=neon，则不添加以下 avx2ki 链接选项（NEON 头文件随工具链自带，无需额外链接）
build:linux_aarch64 --copt=-I/usr/local/ksl/include/
build:linux_aarch64 --cxxopt=-I/usr/local/ksl/include/
build:linux_aarch64 --linkopt=-L/usr/local/ksl/lib/
build:linux_aarch64 --linkopt=-lavx2ki
build:linux_aarch64 --linkopt=-lm

# Rule（必须）：移除 x86 AVX 相关编译选项（在 x86 配置段保留，aarch64 段不添加）
# 注意：在 BUILD 文件和 .bazelrc 中查找并移除/隔离 -mavx, -mavx2, -mavx512f, -msse4.1, -msse4.2, -msse2 等

# Suggestion（建议）：基础编译兼容选项
build:linux_aarch64 --copt=-fsigned-char
build:linux_aarch64 --cxxopt=-fsigned-char
build:linux_aarch64 --copt=-Werror=conversion
build:linux_aarch64 --cxxopt=-Werror=conversion
build:linux_aarch64 --copt=-march=armv8.5-a
build:linux_aarch64 --cxxopt=-march=armv8.5-a
# 若编译器/硬件不支持 armv8.5-a，将上述 armv8.5-a 改为 armv8-a
```

> **关于 `-mavx`/`-mavx2` 的处理（Rule 级别，必须）**：检查 `.bazelrc` 和各 `BUILD` 文件中是否存在 `-mavx`/`-mavx2` 等编译选项，通过架构宏或构建配置段进行隔离，确保这些选项只在 x86 配置下生效。

### 案例 2：CMake 项目

在 `CMakeLists.txt` 中添加全局编译选项：

```cmake
# CMakeLists.txt
if(CMAKE_SYSTEM_PROCESSOR STREQUAL "aarch64")
    # Rule（必须，仅当报告有 `INTRINSICS_LIBRARY`/`INTRINSICS` Rule 条目且 AVX_STRATEGY=ksl 时）：链接 avx2ki 库
    # 若 AVX_STRATEGY=neon，则跳过以下 avx2ki 链接（NEON 无需额外库）
    include_directories(/usr/local/ksl/include/)
    link_directories(/usr/local/ksl/lib/)
    link_libraries(avx2ki m)

    # Rule（必须）：移除 x86 AVX 选项
    string(REPLACE "-mavx2" "" CMAKE_C_FLAGS "${CMAKE_C_FLAGS}")
    string(REPLACE "-mavx2" "" CMAKE_CXX_FLAGS "${CMAKE_CXX_FLAGS}")
    string(REPLACE "-mavx" "" CMAKE_C_FLAGS "${CMAKE_C_FLAGS}")
    string(REPLACE "-mavx" "" CMAKE_CXX_FLAGS "${CMAKE_CXX_FLAGS}")

    # Suggestion（建议）：基础编译兼容选项
    add_compile_options(-fsigned-char -Werror=conversion -march=armv8.5-a)
    # 若编译器/硬件不支持 armv8.5-a，改为：
    # add_compile_options(-fsigned-char -Werror=conversion -march=armv8-a)
endif()
```

### 案例 3：Make 项目

在 `Makefile` 中追加全局编译选项：

```makefile
# Makefile
ifeq ($(shell uname -m),aarch64)
    # Rule（必须，仅当报告有 `INTRINSICS_LIBRARY`/`INTRINSICS` Rule 条目且 AVX_STRATEGY=ksl 时）：链接 avx2ki 动态库
    # 若 AVX_STRATEGY=neon，则跳过以下 avx2ki 链接（NEON 无需额外库）
    CFLAGS   += -I/usr/local/ksl/include/
    CXXFLAGS += -I/usr/local/ksl/include/
    LDFLAGS  += -L/usr/local/ksl/lib/ -lavx2ki -lm

    # Rule（必须）：移除 x86 AVX 相关选项
    CFLAGS   := $(filter-out -mavx -mavx2 -mavx512f -msse4.1 -msse4.2 -msse2,$(CFLAGS))
    CXXFLAGS := $(filter-out -mavx -mavx2 -mavx512f -msse4.1 -msse4.2 -msse2,$(CXXFLAGS))

    # Suggestion（建议）：基础编译兼容选项
    CFLAGS   += -fsigned-char -Werror=conversion -march=armv8.5-a
    CXXFLAGS += -fsigned-char -Werror=conversion -march=armv8.5-a
    # 若编译器/硬件不支持 armv8.5-a，改为 -march=armv8-a
endif()
```

> **双架构兼容说明**：上述选项仅在鲲鹏构建时生效（通过构建系统的架构判断或配置段隔离），不影响 x86 编译。

## 执行流程

1. **识别构建系统类型**：项目根目录扫描 `BUILD` / `WORKSPACE`（Bazel）、`CMakeLists.txt`（CMake）、`Makefile`（Make）
2. **按 `AVX_STRATEGY` 决定 avx2ki 链接选项**：
   - `ksl`：添加 `-I/usr/local/ksl/include/` 与 `-L/usr/local/ksl/lib/ -lavx2ki -lm`
   - `neon`：**不添加** avx2ki 链接（NEON 头文件随工具链自带）
   - `disable`：**不添加** avx2ki 链接
3. **移除 x86 AVX/SSE 选项**（Rule 级别，必须）：在 aarch64 配置段中过滤掉 `-mavx*` / `-mavx512*` / `-msse*`
4. **添加基础兼容选项**（Suggestion）：`-fsigned-char` / `-march=armv8.5-a`（或 `armv8-a`）/ `-Werror=conversion`
5. **验证**：双架构编译通过（参考 [source-migration-scan.md](../source-migration-scan.md) 4.3 节）

## 失败处置

| 现象 | 处置 |
|------|------|
| 链接报 `cannot find -lavx2ki` | 确认 4.2 阶段已成功安装 KSL；检查 `LD_LIBRARY_PATH` 是否包含 `/usr/local/ksl/lib/` |
| `march=armv8.5-a` 编译器报错 | 降级为 `-march=armv8-a`；GCC ≥ 9 支持 armv8.5-a |
| x86 构建意外包含了 aarch64 段 | 检查 `.bazelrc` 是否用 `--config=linux_aarch64` 隔离；CMake 用 `if(CMAKE_SYSTEM_PROCESSOR STREQUAL "aarch64")` 隔离；Make 用 `ifeq ($(shell uname -m),aarch64)` 隔离 |
| 字符比较结果与 x86 不一致 | 确认已添加 `-fsigned-char`；或在源码中显式使用 `signed char` |
| 隐式类型转换编译失败 | 确认已添加 `-Werror=conversion`；按编译错误逐个修正 |
