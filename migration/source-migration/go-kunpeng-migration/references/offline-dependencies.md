# 离线依赖预检（弱网/离线鲲鹏环境）

> 目标环境通常为离线或受限网络（`proxy.golang.org` / `sum.golang.org` 不可达）。所需的网络下载须在有网环境提前完成，迁移机上只做本地读取。阶段 1 环境检测和 阶段 2 依赖分析报告是预下载的输入。

## 1. 提取器构建（CPG，阶段 5）

`scripts/plan9-cfg/` 已内置 `vendor/`（gasm-sdk v0.38.0，约 1.5MB），模块不再需要代理。唯一外部依赖是 `Go >= 1.23` 工具链（`prepare.py` 校验最低版本 `go1.23.0`），主机已有更高版本 Go 时可直接复用；完全离线且主机 Go 过旧时通过预下载 tarball 提供。

国内镜像约定（禁止在迁移中直连 `go.dev` / `proxy.golang.org` / `github.com` 下载）：
- Go tarball：首选 `https://mirrors.aliyun.com/golang/`，备选官方中国镜像 `https://golang.google.cn/dl/`。
- Go 模块代理：`https://goproxy.cn` 优先，`https://goproxy.io` 备选。
- GitHub releases 加速前缀：`https://ghfast.top/` 或 `https://gh-proxy.com/`（第三方代理有时效性，失效时更换）。

```bash
# 有网机器：预下载 Go >= 1.23 工具链（示例 go1.23.12，阿里云镜像实测可达）
curl -LO https://mirrors.aliyun.com/golang/go1.23.12.linux-amd64.tar.gz
curl -LO https://mirrors.aliyun.com/golang/go1.23.12.linux-arm64.tar.gz

# 迁移机：解压后指向其 bin/go 构建提取器（完全离线）
tar -C "$WORK_DIR/build" -xzf go1.23.12.linux-arm64.tar.gz
python3 -B "$SKILL_DIR/scripts/plan9-cfg/prepare.py" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
  --build-go "$WORK_DIR/build/go/bin/go"

# 验证零网络：成功后 cache/modules 必须为空
find "$WORK_DIR/build/plan9-cfg/cache/modules" -mindepth 1 | wc -l   # 期望 0
```

下载与校验说明：
- 有网机器默认 `--goproxy` 指向 `goproxy.cn`（`goproxy.io` 在大文件上偶发 TLS 超时）；`GOVCS=*:off` 会禁用 `direct` 回退。
- 在线路径首次约下载 250MB 工具链模块（超时 900s），缓存随 `$WORK_DIR` 持久化；已有 tarball 时优先用 `--build-go`。
- `GOSUMDB` 注意：工具链模块下载强制校验 checksum，`GOSUMDB=off` 会被 Go 拒绝；仅在使用 `--build-go` 的完全离线环境传 `--gosumdb=off`。

## 2. 预下载清单（有网机器按 阶段 1/2 产出执行）

| 依赖 | 用途 | 获取方式 | 迁移机消费方式 |
|---|---|---|---|
| `Go >= 1.23` 工具链 tarball（主机 Go 过旧时） | 提取器构建 | `https://mirrors.aliyun.com/golang/go1.23.12.linux-<arch>.tar.gz`（备选 golang.google.cn/dl） | `--build-go <解压路径>/bin/go` |
| 项目指定 Go 版本 tarball | 项目编译/测试（阶段 1 检测） | `https://mirrors.aliyun.com/golang/go<版本>.linux-arm64.tar.gz` | 解压至 `$WORK_DIR/build/`，`GOROOT`/`PATH` 注入 |
| DevKit CLI tarball（aarch64） | 阶段 4 DevKit 扫描 | 见 [devkit-download.md](../source-migration-scan/references/devkit-download.md)；本地已有包优先，华为云镜像 `kunpeng/archive/DevKit/Packages/` 兜底 | 解压取 `devkit`，`$WORK_DIR/devkit/` |
| benchstat（amd64+arm64 静态二进制） | 端到端基准对比 | `GOPROXY=https://goproxy.cn,https://goproxy.io go install golang.org/x/perf/cmd/benchstat@latest` 后拷出二进制 | 放 `PATH` 或 `$WORK_DIR/build/bin/` |
| 项目 Go 模块依赖 | 阶段 4 起的编译与测试 | `GOPROXY=https://goproxy.cn,https://goproxy.io go mod download all`（在项目副本执行，覆盖 amd64/arm64） | 打包 `$GOMODCACHE` 到 `downloads/gomodcache/`；迁移机 `GOPROXY=off` 使用 |
| CGO 的 ARM 依赖库 | CGO 项目（阶段 2 列出） | 阶段 2 依赖分析报告的待确认项 | `downloads/` |

命令示例（有网机器，`<proj>` 为项目副本）：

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

# 工具链
export GOROOT="$WORK_DIR/build/go" && export PATH="$GOROOT/bin:$PATH"
```

## 4. 失败处理

提取器 `prepare` 失败的处理要求见 [exception-handling.md](exception-handling.md) 第 2 节：禁止静默降级，改为指向主机已有的 `Go >= 1.23` 或预下载 tarball 并传 `--build-go` 重试。按上述清单准备完毕后，提取器可在断网环境构建成功。
