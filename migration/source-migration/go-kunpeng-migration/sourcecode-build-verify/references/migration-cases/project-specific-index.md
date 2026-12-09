# 项目构建与环境案例路由索引

> 按报错日志关键字或现象描述匹配下表，定位案例 ID 后按行号范围读取 [project-specific-cases.md](project-specific-cases.md)（不要整份加载）。文件名里的 `project-specific` 是历史命名。

| 案例 ID | 摘要 | 关键字 | 行号范围 |
|---------|------|--------|----------|
| PROJECT-01 | 私有 Go 模块仓库无权限访问 | `Permission denied (publickey)`, `could not read Username` | `L6-L26` |
| PROJECT-02 | Blade 构建系统 Go 目标在 arm64 上编译失败 | `blade: error`, `go_binary target`, `build failed` | `L28-L62` |
| PROJECT-05 | Go 程序运行时找不到 ARM 版动态库 | `error while loading shared libraries`, `cannot open shared object` | `L64-L87` |
| PROJECT-06 | Makefile 中硬编码了 x86 编译目标 | 现象：Makefile 只产出 amd64；`GOARCH=amd64` 硬编码 | `L89-L121` |
