# 提前构建与全仓构建回执

阶段 3 在切换依赖之前先编译一次原项目，把依赖下载不了、项目本来就编译不过一类问题并入统一提问。只有存在待迁移的 Plan 9 汇编时才执行，纯 Go 项目和只有 CPU 探测函数的项目自动跳过。

## 1. 命令

```bash
python3 -B "$SKILL_DIR/scripts/go_verify_gate.py" baseline --phase early \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --go "$PROJECT_GO"
```

| `--phase` | 时机 | 做什么 | 是否阻断 |
| :--- | :--- | :--- | :--- |
| `early` | 阶段 3 提问和切换依赖之前 | amd64、arm64 各构建一次，下载目标包测试的依赖 | 提问前必须结束 |
| `prewarm` | `early` 之后，放到后台 | 编译源码分析工具，编译目标包测试用到的依赖 | 不阻断，退出码恒为 0 |
| `probe` | 阶段 4 入口 | 源码、依赖和 Go 版本没有变化时沿用 `early`，否则重新构建 | 不通过不得继续 |
| `ready` | 阶段 4 适配完成后 | 默认与负向标签的全仓构建 | 不通过不得继续 |

回执写在 `reports/baseline_<phase>_receipt.json`。`early` 与 `prewarm` 单次构建默认限时 900 秒，工具超时要相应放宽；超时后用更大的 `--timeout-sec` 重跑，已编译的部分有缓存。

`early` 不修改源码，可以与合并待确认项同时进行。`early` 运行期间不得切换依赖。

## 2. `early` 的结果处理

| 退出码 | 含义 | 处理 |
| :--- | :--- | :--- |
| 0 | 通过，或项目没有待迁移的 Plan 9 汇编 | 继续阶段 3 |
| 1 | 原项目的 amd64 构建不通过 | 读 `reports/stage_3_pending_items.md`，与其他待确认项一起提问 |
| 1，没有待确认项 | 构建超时、因内存不足被终止，或 Go 低于要求的版本，还没有结论 | 按 `next_action` 调大时限、空出内存或装好 Go 后重跑，不提问 |
| 2 | 依赖下载超时、鉴权失败，或没有可用的 Go | 同上；`go_unavailable` 时装好 Go 后重跑 |

- 问题编号为 `env_go_proxy_offline`、`build_dependency_auth`、`build_source_broken`。阶段 1 已有同名问题时只问一次，用 `state_manager.py decision` 登记。
- 用户补齐条件后重跑 `early`，问题清单随之更新。
- `arm64_error_packages` 是阶段 4 的工作，只作记录，严禁在阶段 3 修源码。

## 3. `probe` 失败的来源

`failure_origin` 由切换前后两次构建比较得出：

| 取值 | 含义 | 处理 |
| :--- | :--- | :--- |
| `dependency-switch` | 切换前通过，切换后失败，或出现新的失败包 | 核查或回滚依赖切换 |
| `project` | 切换之前就是这些包失败 | 不回滚切换，按 `build_source_broken` 的决策补齐条件 |
| `environment` | 源码与依赖没变，结果却变了 | 核对 Go 版本、缓存和磁盘空间 |
| `unknown` | 没有可比较的记录 | 先核查依赖切换 |

联网、鉴权故障和中断的构建不给出 `failure_origin`，按 `next_action` 处理后重跑。

## 4. ARM64 主机上的 amd64 构建

主机缺 `x86_64-linux-gnu-gcc` 时：

- 项目自己有 CGO 文件：跳过，步骤记 `skipped_cgo_cross`。
- 项目没有 CGO 文件：照常构建。失败时可能是依赖需要 CGO，记 `amd64_inconclusive`，不算不通过；安装交叉编译器后可得到结论。
- 两种架构报同一条错误，或之前的构建通过过：按真实失败处理。

## 5. 交付前核对

`plan9_deliver.py run` 开始迁移前核对 `probe` 与 `ready` 两份回执。没有运行、没有通过，或之后 `go.mod`、`go.sum`、`go.work`、`vendor/modules.txt` 变了，都会返回 `run-baseline`，按 `commands` 的顺序执行即可。`ready` 必须在 CGO 与构建标签适配完成之后运行。

正例：`early` 报私有依赖鉴权失败，把 `build_dependency_auth` 与其余问题一次问清，用户配好凭据后重跑通过，再切换依赖。
反例：`early` 还没结束就提问或切换依赖；看到 ARM64 编译错误就在阶段 3 改源码；手写回执让交付命令放行。
