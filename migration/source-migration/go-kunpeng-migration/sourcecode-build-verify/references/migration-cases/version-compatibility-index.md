# 版本兼容性案例路由索引

> 从编译错误日志提取关键字匹配下表，定位案例 ID 后按行号范围读取 [version-compatibility-cases.md](version-compatibility-cases.md)（不要整份加载）。一个报错串只对应一个案例 ID。

| 案例 ID | 摘要 | 关键字 | 行号范围 |
|---------|------|--------|----------|
| VERSION-01 | Go 版本过低不支持 arm64 特性 | `go.mod requires go >=`, `undefined: min`, `undefined: max` | `L6-L27` |
| VERSION-02 | CGO 依赖的 C 库版本与 ARM 环境不匹配 | `undefined reference to`, `undefined symbol:` | `L29-L64` |
| VERSION-03 | Go 模块依赖版本在 arm64 上有已知 bug | `panic: runtime error`, `arm64 bug` | `L66-L83` |
| VERSION-04 | Bazel rules_go 版本过旧不支持 arm64 | `no such target`, `linux_arm64`, `rules_go` | `L85-L111` |
| VERSION-05 | Go 模块 replace 指向的本地路径在 ARM 上不存在 | `replacing`, `directory ... does not exist` | `L113-L128` |
| VERSION-06 | CGO 编译器版本不兼容导致链接失败 | `ld.lld: error: incompatible object file`, `cannot use 'xxx.o' with output` | `L130-L153` |
