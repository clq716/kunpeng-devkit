# 项目特有案例路由索引

> 从编译错误日志提取关键字匹配下表，定位案例 ID 后按行号范围读取 [project-specific-cases.md](project-specific-cases.md)（不要整份加载）。

| 案例 ID | 摘要 | 关键字 | 行号范围 |
|---------|------|--------|----------|
| PROJECT-01 | 私有 Go 模块仓库无权限访问 | `Permission denied`, `Authentication failed`, `could not read Username` | `L7-L49` |
| PROJECT-02 | Blade 构建系统 Go 目标在 arm64 上编译失败 | `blade`, `go_library`, `go_binary`, `arm64` | `L53-L97` |
| PROJECT-03 | CI/CD 流水线缺少 arm64 构建节点 | `ci`, `pipeline`, `jenkins`, `gitlab` | `L101-L149` |
| PROJECT-04 | Docker 构建缺少 arm64 基础镜像 | `docker`, `manifest`, `platform`, `arm64` | `L153-L190` |
| PROJECT-05 | Go 程序运行时找不到 ARM 版动态库 | `error while loading shared libraries`, `cannot open shared object` | `L194-L242` |
| PROJECT-06 | Makefile 中硬编码了 x86 编译目标 | `Makefile`, `amd64`, `GOARCH`, `go build` | `L246-L292` |
