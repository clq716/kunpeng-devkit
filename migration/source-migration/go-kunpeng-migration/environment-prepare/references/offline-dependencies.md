# 离线依赖预检（弱网/离线鲲鹏环境）

> 目标环境通常为离线或受限网络。国内直连 `go.dev`、`proxy.golang.org`、`sum.golang.org` 与裸连 `github.com` 常不可达，所需下载须在有网环境提前完成，迁移机只做本地读取。阶段 1 环境检测与阶段 2 依赖分析报告是预下载输入。

## 0. 阶段 1 离线自动安装

`tool_installer.py --offline --offline-dir <目录>` 不联网，只用目录里按真实资产名放好的预下载包（Go tarball、`DevKit-CLI-*.tar.gz`、`bazel-<版本>-linux-<架构>`），装完同样校验、登记并写报告。资产名与版本以 [tool-sources.json](../assets/tool-sources.json) 为准，缺哪个资产对应项就失败并进待确认项。系统包离线时不自动安装，改用发行版离线源或手动装。

## 1. 提取器构建（CPG，阶段 4）

`scripts/plan9-cfg/` 已内置 `vendor/`（gasm-sdk v0.38.0，约 1.5MB），无需模块代理。唯一外部依赖是 `Go >= 1.23` 工具链（`prepare.py` 校验最低版本 `go1.23.0`）；主机已有可用版本时直接复用，否则通过预下载 tarball 提供。

国内环境常用中国镜像或国内代理（`mirrors.aliyun.com/golang/`、`goproxy.cn`、`ghfast.top` 等地址列表见 [build-tools-reference.md](build-tools-reference.md)），预下载示例：

```bash
# 有网机器：预下载 Go >= 1.23 工具链（示例 go1.23.12，阿里云镜像实测可达）
curl -LO https://mirrors.aliyun.com/golang/go1.23.12.linux-amd64.tar.gz
curl -LO https://mirrors.aliyun.com/golang/go1.23.12.linux-arm64.tar.gz

# 迁移机：解压到机器级目录并登记（每台机器一次，之后所有任务复用），再指向其 bin/go 构建提取器
tar -xzf go1.23.12.linux-arm64.tar.gz -C /tmp && mv /tmp/go /opt/kunpeng-migration/tools/go1.23.12
python3 -B "$SKILL_DIR/scripts/tool_registry.py" register --key go_cpg --path /opt/kunpeng-migration/tools/go1.23.12
python3 -B "$SKILL_DIR/scripts/plan9-cfg/prepare.py" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
  --build-go /opt/kunpeng-migration/tools/go1.23.12/bin/go

# 验证零网络：成功后 cache/modules 必须为空
find "$WORK_DIR/build/plan9-cfg/cache/modules" -mindepth 1 | wc -l   # 期望 0
```

- 弱网或离线环境使用 `GOPROXY=https://goproxy.cn,https://goproxy.io`（`goproxy.io` 大文件偶发 TLS 超时；设 `GOVCS=*:off` 可禁用 `direct` 回退）。
- 在线路径首次构建约下载 250MB 模块（超时 900s），缓存随 `$WORK_DIR` 持久化；已有 tarball 时优先用 `--build-go`。
- `GOSUMDB=off` 在线上环境会被 Go 拒绝；仅在使用 `--build-go` 的完全离线环境传 `--gosumdb=off`。

## 2. 预下载清单（有网机器按阶段 1/2 产出执行）

| 依赖 | 用途 | 获取方式 | 迁移机消费方式 |
|---|---|---|---|
| `Go >= 1.23` 工具链 tarball（主机 Go 过旧时） | 提取器构建 | `https://mirrors.aliyun.com/golang/go1.23.12.linux-<arch>.tar.gz`（备选 golang.google.cn/dl） | 解压到 `/opt/kunpeng-migration/tools/go<版本>/` 后 `tool_registry.py register --key go_cpg` |
| 项目指定 Go 版本 tarball | 项目编译/测试（阶段 1 检测） | `https://mirrors.aliyun.com/golang/go<版本>.linux-arm64.tar.gz` | 解压到 `/opt/kunpeng-migration/tools/go<版本>/` 后 `tool_registry.py go-add --path <目录>`，不要全局设置 `GOROOT` |
| `clang` + `objdump` | 阶段 4 `c2plan9.py` 编译转码 | 使用系统发行版标准包（如 `clang`、`llvm`、`binutils` 离线安装包） | `tool_registry.py register --key clang --path <clang>` |
| DevKit CLI tarball | 阶段 4 DevKit 扫描 | 按主机架构取 `DevKit-CLI-<版本>-Linux-Kunpeng.tar.gz` 或 `-Linux-x86-64.tar.gz`，文件名与镜像目录见 [devkit-download.md](devkit-download.md) | 解压取 `devkit`，`tool_registry.py register --key devkit --path <devkit>` |
| Sonic Native（仅特例） | Sonic Native 项目 | 仅当选定 `sonic-native` 路线时按 [native-loader-migration.md](../../source-migration-scan/references/native-loader-migration.md) 离线打包编译 | 登记 `custom_llvm_clang`、`asm2arm_tool`、`asm2arm_link_ld` |
| benchstat | 端到端基准对比 | `GOPROXY=https://goproxy.cn,https://goproxy.io go install golang.org/x/perf/cmd/benchstat@<commit>`（无 tag，钉 commit）后拷出二进制 | `tool_registry.py register --key benchstat --path <benchstat>`，或放进 `PATH` |
| 项目 Go 模块依赖 | 阶段 4 起的编译与测试 | `GOPROXY=https://goproxy.cn,https://goproxy.io go mod download all`（在工作副本执行，覆盖 amd64/arm64） | 打包 `$GOMODCACHE` 到 `downloads/gomodcache/`；迁移机 `GOPROXY=off` 使用 |
| CGO 的 ARM 依赖库 | CGO 项目（阶段 2 列出） | 阶段 2 依赖分析报告的待确认项 | `downloads/` |

版本、架构与校验要求见 [download-verification.md](download-verification.md)；资产名以 [tool-sources.json](../assets/tool-sources.json) 为准。

命令示例（有网机器，`<proj>` 为工作副本）：

```bash
# 项目依赖：双架构下载并打包模块缓存（必须显式指定国内可达代理；
# go 默认 GOPROXY=proxy.golang.org 在国内网络不可达）
cd <proj> && GOPROXY=https://goproxy.cn,https://goproxy.io go mod download all
tar -czf gomodcache.tar.gz -C "$(go env GOMODCACHE)/.." "$(basename "$(go env GOMODCACHE)")"
```

## 3. 迁移机侧注入约定

```bash
# 模块缓存（项目依赖离线化）
GOMODCACHE="$WORK_DIR/downloads/gomodcache/pkg/mod" GOPROXY=off <go> build ./...

# 工具链：把需要的那一版 Go 的 bin 放进 PATH。不要全局 export GOROOT，
# 它会让机器上所有版本的 go 共用一个根目录
PATH="/opt/kunpeng-migration/tools/go<版本>/bin:$PATH" go version
```

工具本体的安装位置与登记方式见 [tool-registry.md](tool-registry.md)。

## 4. 失败处理

提取器 `prepare` 失败的处理要求见 [exception-handling.md](../../references/exception-handling.md) 第 2 节：禁止静默降级，改为指向主机已有的 `Go >= 1.23` 或预下载 tarball 并传 `--build-go` 重试。
