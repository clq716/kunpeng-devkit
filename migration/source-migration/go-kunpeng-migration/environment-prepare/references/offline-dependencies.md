# 离线依赖预检（弱网/离线鲲鹏环境）

> 目标环境通常为离线或受限网络。国内直连 `go.dev`、`proxy.golang.org`、`sum.golang.org` 与裸连 `github.com` 常不可达，所需下载须在有网环境提前完成，迁移机只做本地读取。阶段 1 环境检测与阶段 2 依赖分析报告是预下载输入。

## 1. 阶段 1 离线自动安装

`tool_installer.py --offline --offline-dir <目录>` 不联网，只用目录里按真实资产名放好的预下载包（Go tarball、`DevKit-AI-Migration-Tool-*.tar.gz`、`bazel-<版本>-linux-<架构>`），装完同样校验、登记并写报告。资产名与版本以 [tool-sources.json](../assets/tool-sources.json) 为准，其中 Go 的版本按 `go.mod` 确定，规则见 [build-tools-reference.md](build-tools-reference.md)。缺哪个资产对应项就失败并进待确认项。系统包离线时不自动安装，改用发行版离线源或手动装。

## 2. 提取器构建（CPG，阶段 4）

内置 `scripts/plan9-analysis/plan9-cfg/vendor/` 已含 gasm-sdk v0.38.0，无需模块代理；`prepare` 要求 Go 1.23+，可用本机或预下载 tarball。

国内镜像与代理见 [build-tools-reference.md](build-tools-reference.md)，预下载示例：

```bash
# 有网机器：预下载 Go >= 1.23（示例 go1.23.12）
curl -LO https://mirrors.aliyun.com/golang/go1.23.12.linux-amd64.tar.gz
curl -LO https://mirrors.aliyun.com/golang/go1.23.12.linux-arm64.tar.gz

# 迁移机：解压并登记（每台机器一次），再指向其 bin/go 构建提取器
tar -xzf go1.23.12.linux-arm64.tar.gz -C /tmp && mv /tmp/go /opt/kunpeng-migration/tools/go1.23.12
python3 -B "$SKILL_DIR/scripts/tool_registry.py" register --key go_cpg --path /opt/kunpeng-migration/tools/go1.23.12
```

重新预检并确认 `asm_judgment_context.go_bin` 已指向可执行的 Go 1.23+。按[操作说明](../../source-migration-scan/references/plan9/plan9-operator-workflow.md)读取 `BUILD_GO` 并构建。不得用另一份 PATH 工具覆盖已确认的版本。

```bash
python3 -B "$SKILL_DIR/scripts/plan9-analysis/plan9_analyzer.py" prepare --build-go "$BUILD_GO" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" || exit 1
find "$WORK_DIR/build/plan9-cfg/cache/modules" -mindepth 1 | wc -l   # 新工作目录期望 0
```

提取器内置依赖，`--goproxy` 与 `--gosumdb` 默认均为 `off`；缺源码或 `vendor/` 先修复内置分析器目录。项目 Go 模块依赖另行准备。

## 3. 预下载清单（有网机器按阶段 1/2 产出执行）

| 依赖 | 用途 | 获取方式 | 迁移机消费方式 |
|---|---|---|---|
| `Go >= 1.23` 工具链 tarball（主机 Go 过旧时） | 提取器构建 | `https://mirrors.aliyun.com/golang/go1.23.12.linux-<arch>.tar.gz` | 解压到 `/opt/kunpeng-migration/tools/go<版本>/` 后 `tool_registry.py register --key go_cpg` |
| 项目指定 Go 版本 tarball | 项目编译/测试（阶段 1 检测） | `https://mirrors.aliyun.com/golang/go<版本>.linux-arm64.tar.gz` | 解压到 `/opt/kunpeng-migration/tools/go<版本>/` 后 `tool_registry.py go-add --path <目录>`，不要全局设置 `GOROOT` |
| `clang` + `objdump` | 阶段 4 `c2plan9.py` 编译转码 | 使用系统发行版标准包（如 `clang`、`llvm`、`binutils` 离线安装包） | `tool_registry.py register --key clang --path <clang>` |
| AI Migration Tool tarball | 阶段 4 扫描 | 见 [ai-migration-download.md](ai-migration-download.md) | 解压取 `ai-migration` 后 `register --key ai_migration` |
| Sonic Native（仅特例） | Sonic Native 项目 | 仅当选定 `sonic-native` 路线时按 [native-loader-migration.md](../../source-migration-scan/references/native-loader-migration.md) 离线打包编译 | 登记 `custom_llvm_clang`、`asm2arm_tool`、`asm2arm_link_ld` |
| benchstat | 端到端基准对比 | `GOPROXY='https://goproxy.cn\|https://mirrors.aliyun.com/goproxy/\|https://goproxy.io\|direct' GOSUMDB=sum.golang.google.cn go install golang.org/x/perf/cmd/benchstat@<commit>`（无 tag，钉 commit）后拷出二进制 | `tool_registry.py register --key benchstat --path <benchstat>`，或放进 `PATH` |
| 项目 Go 模块依赖 | 阶段 4 起的编译与测试 | `GOPROXY='https://goproxy.cn\|https://mirrors.aliyun.com/goproxy/\|https://goproxy.io\|direct' GOSUMDB=sum.golang.google.cn go mod download all`（在工作副本执行，覆盖 amd64/arm64） | 打包 `$GOMODCACHE` 到 `downloads/gomodcache/`；迁移机 `GOPROXY=off` 使用 |
| CGO 的 ARM 依赖库 | CGO 项目（阶段 2 列出） | 阶段 2 依赖分析报告的待确认项 | `downloads/` |

版本、架构与校验要求见 [download-verification.md](download-verification.md)；资产名以 [tool-sources.json](../assets/tool-sources.json) 为准。

命令示例（有网机器，`<proj>` 为工作副本）：

```bash
# 项目依赖：双架构下载并打包模块缓存（显式指定国内可达代理）
cd <proj> && GOPROXY='https://goproxy.cn|https://mirrors.aliyun.com/goproxy/|https://goproxy.io|direct' GOSUMDB=sum.golang.google.cn go mod download all
tar -czf gomodcache.tar.gz -C "$(go env GOMODCACHE)/.." "$(basename "$(go env GOMODCACHE)")"
```

## 4. 迁移机侧注入约定

代理为 `off` 且未注入缓存时，门禁脚本只读使用宿主 `GOMODCACHE`。仍缺依赖时注入：

```bash
# 模块缓存（项目依赖离线化；按实际解压结构指向 pkg/mod 或根目录）
GOMODCACHE="$WORK_DIR/downloads/gomodcache/pkg/mod" GOPROXY=off <go> build ./...

# 工具链：所需 Go 的 bin 放进 PATH，不要全局 export GOROOT（会共用根目录）
PATH="/opt/kunpeng-migration/tools/go<版本>/bin:$PATH" go version
```

默认优先复用机器共享缓存 `/opt/kunpeng-migration/cache/gomodcache`（`tool_registry.py register --key gomodcache --path <目录>` 可覆盖，阶段 1 自动初始化）；严禁执行 `go clean -modcache`。

工具本体的安装位置与登记方式见 [tool-registry.md](tool-registry.md)。

## 5. 失败处理

提取器 `prepare` 失败的处理要求见 [exception-handling.md](../../references/exception-handling.md) 第 2 节：禁止静默降级，改为指向主机已有的 `Go >= 1.23` 或预下载 tarball 并传 `--build-go` 重试。
