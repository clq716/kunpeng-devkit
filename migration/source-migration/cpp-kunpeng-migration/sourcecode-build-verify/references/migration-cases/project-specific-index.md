# 项目特有路由索引

## P 系列案例索引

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
