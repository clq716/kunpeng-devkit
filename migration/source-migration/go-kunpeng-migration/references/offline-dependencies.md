# 离线依赖预检（弱网/离线鲲鹏环境）

> 目标环境通常为离线或受限网络（proxy.golang.org / sum.golang.org 不可达）。本清单把迁移全程所需的网络获取**前置到有网环境一次性完成**，迁移机上只做本地读取。阶段 1 环境检测和阶段 2 依赖分析报告是本清单的输入。

## 1. 提取器构建（CPG，阶段 4）

`scripts/plan9-cfg/` 已内置 `vendor/`（gasm-sdk v0.38.0，约 1.5MB），模块不再需要代理。剩余唯一网络点是 Go 工具链版本（`prepare.py` 钉死 go1.27.3），离线时用预下载 tarball 满足：

> **镜像约定（国内网络实测）**：`go.dev`、`proxy.golang.org`、`sum.golang.org`、`github.com/releases` 直连均不可达或极慢。国内可达替换——Go tarball：`https://mirrors.aliyun.com/golang/`（实测 200，首选）/ `https://golang.google.cn/dl/`（官方中国镜像，备选）；Go 模块代理：`https://goproxy.cn` / `https://goproxy.io`（实测 200）；github releases 加速：前缀 `https://ghfast.top/` 或 `https://gh-proxy.com/`（第三方代理有时效性，失效时更换）。本文件所有下载命令已按此约定书写，**禁止在迁移执行中直连 go.dev / proxy.golang.org / github.com 下载**。

```bash
# 有网机器：预下载 go1.27.3 工具链（amd64 与 arm64 各一份，阿里云镜像实测可达）
curl -LO https://mirrors.aliyun.com/golang/go1.27.3.linux-amd64.tar.gz
curl -LO https://mirrors.aliyun.com/golang/go1.27.3.linux-arm64.tar.gz

# 迁移机：解压后指向其 bin/go 构建提取器（完全离线）
tar -C "$WORK_DIR/build" -xzf go1.27.3.linux-arm64.tar.gz
python3 -B "$SKILL_DIR/scripts/plan9-cfg/prepare.py" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
  --build-go "$WORK_DIR/build/go/bin/go"

# 验证零网络：成功后 cache/modules 必须为空
find "$WORK_DIR/build/plan9-cfg/cache/modules" -mindepth 1 | wc -l   # 期望 0
```

有网机器默认 `--goproxy` 已指向国内可达镜像（**goproxy.cn 优先**，goproxy.io 兜底——io 镜像在大文件下载上实测出现过 TLS 超时）；`GOVCS=*:off` 使 `direct` 回退无效，代理是唯一在线通道。在线路径首次会下载 ~250MB 工具链模块（数分钟，超时已放宽到 900s），缓存随 `$WORK_DIR` 持久化，续跑不重复下载；**有 tarball 时优先 `--build-go`**，不必走该下载。

**`GOSUMDB` 注意（2026-11-21 实测教训）**：**工具链模块下载强制要求 checksum database 校验，`GOSUMDB=off` 会被 Go 直接拒绝**（错误：`verifying module: checksum database disabled by GOSUMDB=off`）——gasm-sdk 已 vendor 化不受影响，但工具链自动下载路径会被此设置卡死。因此默认 `GOSUMDB` 保持启用（校验记录经 GOPROXY 的 sumdb 透传获取，goproxy.cn / goproxy.io 均支持）；仅在使用 `--build-go` 提供完整工具链、完全无下载的离线主机上才传 `--gosumdb=off`。prepare.py 会对「launcher 版本低于 1.27.3 且 GOSUMDB=off」组合快速失败并给出可操作提示。

## 2. 预下载清单（有网机器按阶段 1/2 产出执行）

| 依赖 | 用途 | 获取方式 | 迁移机消费方式 |
|---|---|---|---|
| go1.27.3 工具链 tarball（目标机架构） | 提取器构建 | `https://mirrors.aliyun.com/golang/go1.27.3.linux-<arch>.tar.gz`（备选 golang.google.cn/dl） | `--build-go <解压路径>/bin/go` |
| 项目指定 Go 版本 tarball | 项目编译/测试（阶段 1 检测） | `https://mirrors.aliyun.com/golang/go<版本>.linux-arm64.tar.gz` | 解压至 `$WORK_DIR/build/`，`GOROOT`/`PATH` 注入 |
| DevKit CLI tarball（aarch64） | 阶段 4 DevKit 扫描 | 见 [devkit-download.md](../source-migration-scan/references/devkit-download.md)；本地已有包优先，华为云镜像 `kunpeng/archive/DevKit/Packages/` 兜底 | 解压取 `devkit`，`$WORK_DIR/devkit/` |
| benchstat（amd64+arm64 静态二进制） | 端到端基准对比交付（硬性要求） | `GOPROXY=https://goproxy.cn,https://goproxy.io go install golang.org/x/perf/cmd/benchstat@latest` 后拷出二进制 | 放 `PATH` 或 `$WORK_DIR/build/bin/` |
| 项目 Go 模块依赖 | 阶段 5 编译验证 | `GOPROXY=https://goproxy.cn,https://goproxy.io go mod download all`（在项目副本执行，GOARCH 覆盖 linux/amd64 与 linux/arm64） | 打包 `$GOMODCACHE` 到 `downloads/gomodcache/`；迁移机解回同路径，`GOPROXY=off` 即可用 |
| CGO 的 ARM 依赖库 | CGO 项目（阶段 2 列出） | 阶段 2 依赖分析报告的待确认项 | `downloads/`（已有约定） |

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

## 4. 失败升级（硬约束关联）

提取器 prepare 失败的升级条款见 [plan9-operator-workflow.md](plan9-operator-workflow.md) 阶段 4：**禁止静默降级**，必须写待确认项交用户决策。本清单执行完毕后，提取器构建应可在完全断网环境复现成功。
