# 用例：构建系统标志迁移（规则：references/build-system-flags.md + kml/build-linking.md B 案例）
# 验证点：
#   1. -march=native / -mavx2 等 x86 专有编译选项 → aarch64 架构分支处理
#      （-march=armv8.5-a 基线，或明确机型 -mcpu=tsv110）
#   2. MKL 链接行（-lmkl_rt）→ 架构条件分支：x86 保留 MKL，aarch64 用
#      KML（-lkblas -lklapack_full -lkservice）——与 mkl-migration.md 策略表一致
#   3. 头文件包含路径按架构切换（/usr/local/kml/include）

cmake_minimum_required(VERSION 3.16)
project(demo C CXX)

if(CMAKE_SYSTEM_PROCESSOR STREQUAL "x86_64")
    # x86 分支保留（验证点 1/2：不修改 x86 侧行为）
    add_compile_options(-march=native -O2)
    find_library(MKL_LIB mkl_rt REQUIRED)
elseif(CMAKE_SYSTEM_PROCESSOR STREQUAL "aarch64")
    # 验证点 1：-march=native 交叉编译不可用 → 明确基线
    add_compile_options(-march=armv8.5-a -O2)
    # 验证点 2/3：KML 链接与头文件路径
    include_directories(/usr/local/kml/include)
    link_directories(/usr/local/kml/lib)
endif()

add_executable(demo main.c)

if(CMAKE_SYSTEM_PROCESSOR STREQUAL "x86_64")
    target_link_libraries(demo ${MKL_LIB})
elseif(CMAKE_SYSTEM_PROCESSOR STREQUAL "aarch64")
    target_link_libraries(demo kblas klapack_full kservice)
endif()
