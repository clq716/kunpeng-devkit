# 版本兼容性案例路由索引

> 本文件是版本兼容性案例库的路由索引。从编译错误日志提取关键字，扫描下方「摘要」列匹配，定位案例 ID 后跳转到 [version-compatibility-cases.md](version-compatibility-cases.md) 查看完整修复方法。

| 案例 ID | 摘要 | 关键字 |
|---------|------|--------|
| VERSION-01 | Go 版本过低不支持 arm64 特性 | `go: go.mod requires go >=`, `undefined:`, `not declared` |
| VERSION-02 | CGO 依赖的 C 库版本与 ARM 环境不匹配 | `undefined reference`, `cannot find -l`, `version mismatch` |
| VERSION-03 | Go 模块依赖版本在 arm64 上有已知 bug | `panic:`, `runtime error`, `arm64 bug` |
| VERSION-04 | Bazel rules_go 版本过旧不支持 arm64 | `no such target`, `linux_arm64`, `rules_go` |
| VERSION-05 | Go 模块 replace 指向的本地路径在 ARM 上不存在 | `replace`, `does not exist`, `cannot find module` |
| VERSION-06 | CGO 编译器版本不兼容导致链接失败 | `ld: error`, `incompatible`, `ABI` |
