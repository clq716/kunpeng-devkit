# 三通道与 Go 参考准入

摘要行（[摘要读法](plan9-brief-routes.md)）用 `Channel` 给出迁移路径，用 `Oracle consistency` 说明 Go 参考能否充当规格与差分对照。操作顺序见[算子工作流](plan9-operator-workflow.md)。

## 1. 通道归属

| `Channel` | 条件 | 做法 |
| :--- | :--- | :--- |
| `A` | 整核 `full`，`c_seed_route` 为 `standard-kernel` | 直接编译内核档位 |
| `B` | `c_seed_route` 为 `go-pure-fallback`、`cross-build-baseline`、`go-family-reference` 或 `upstream-c` | 读上下文包，据参考写 C/ACLE |
| `C` | 其余可实施入口，没有整核也没有可用参考 | 先还原并验证标量 C，见[标量验证](plan9-scalar.md) |

评审路线、`out-of-scope`、`hw-probe` 与冗余 x86 档位不归通道。通道由匹配器按事实算出，进程内匹配、`plan9_match.py` 与 `asset_registry.py match --brief-json` 结论一致。

## 2. Go 参考的一致性准入

`alternative-implementation`、`alternate-branch-logic`、`caller-baseline` 与 `wrapper-baseline` 角色的参考是同族 Go 实现，须通过准入才能当规格与差分对照。分派点有多个实现时按签名兼容优先逐个核对，取第一个通过者。任一项分歧即判 `semantic-mismatch`，全部被拒时入口转通道 C，参考只供阅读。

| 核对项 | 结论 | 含义 |
| :--- | :--- | :--- |
| 签名 | `compatible`、`adapter`、`incompatible` | 参数与结果个数须相同。仅指针、数组、切片或接收者不同记为 `adapter`，差分时按位置传入同一块内存 |
| 写回 | `match`、`mismatch`、`unknown` | 汇编入口与 Go 参考经参数写入的位置须一致，参数名可以不同。源码不完整记为 `unknown` |
| 调用守卫 | `alternate`、`domain-restricted`、`continuation` | `domain-restricted` 表示守卫依赖数据，差分须限定在该范围。`continuation` 表示参考消费入口结果，不是对照 |
| 实现 | `placeholder` | 空函数体、只有 panic 或只返回常量，一律拒绝 |

通过的分级只是差分要采用的比较方式。`bit-exact` 逐位比对；`float-ulp` 按浮点容差，签名含浮点或指令含 `fp_vec_arith` 时给出；`round-trip` 按往返不变量，由探针记录给出。探针记录经 `plan9_match.py --oracle-probes <json>` 接入，以 `function_id` 为键，可改判任一分级。静态分级不证明输出等价，等价由差分确认；差分用例由 `go_diff_matrix.py` 按分级生成，见[差分预言机](plan9-diff-oracle.md)。

- 正例（Good）：分派函数在汇编入口与同签名的 Go 实现之间选择，Go 实现三项核对通过，`c_seed_route` 为 `go-family-reference`。
- 反例（Bad）：参考多一个参数，仍拿它当差分对照；把调用后的续写函数当成整函数基线。

### 跨构建孪生

其他构建下与入口同名的实现（摘要的 `other_build_implementations`）在已定位的入口基线之后、同族参考之前参与准入。只取 `signature_verdict` 为 `compatible` 者，按迁移目标 arm64、其他非 amd64 架构、排除汇编的标签（`purego`、`noasm` 一类）、其余条件排序，前面的没通过核对再试后面的。

| 核对项 | 结论 | 含义 |
| :--- | :--- | :--- |
| 签名、写回、实现 | 同上 | 与同族参考相同 |
| 转发汇编 | `clear`、`mismatch`、`unknown` | 孪生不适用调用守卫，改核对它没有调用本包汇编函数。源码不完整记为 `unknown`，不予准入 |

通过后 `c_seed_route` 为 `cross-build-baseline`，上下文包 `reference` 带 `build_conditions` 与 `differential: cross-build-tags`。孪生与入口同名，不能同进程对拍：`go_oracle.py verify` 跳过 `pure-go` 档，改用 `--baseline-tree "$SOURCE_ROOT"` 或 `--baseline-tags` 走 `baseline-golden`，或用 `go_dual_build_diff.py`。交付 arm64 汇编后须收窄孪生构建标签，避免同名冲突。

- 正例（Good）：`//go:build !amd64` 的同名实现签名兼容、写回一致且不调用本包汇编，入口进入通道 B，差分按构建标签做。
- 反例（Bad）：把孪生当同进程参考，对它跑 `go_oracle.py verify --oracle-mode pure-go`；孪生只是 `return hashAsm(...)` 这样的包装，仍当作独立实现。

## 3. 通道 B 上下文包

```bash
python3 -B "$SKILL_DIR/scripts/plan9_context.py" --work-dir "$WORK_DIR" \
  --analysis-dir "analysis/$TARGET_SLUG" --package "$PACKAGE" --project-root "$PROJECT_ROOT"
```

为包内每个通道 B 入口写 `build/csrc/<包>/<入口>.context.json`，合并五类材料：Go 参考的完整函数体、Go 签名与 ABI0 帧、`optimization` 与 `data_tables`、带角色的原语目录与召回的原语、按信号召回的参考清单。`--symbol` 只出指定入口。匹配结果早于当前分析或三库时报错，先重跑 `plan9_match.py`。

参考只作规格与差分对照，禁止作为交付件。

## 4. 范围外入口的受控降级

`Controlled degradation` 行说明范围外入口的下一步，它不是包级迁移的终点。

| 路径 | 触发 | 动作 |
| :--- | :--- | :--- |
| `arch-incompatible` | 端口 I/O、MSR、系统调用、标志或系统寄存器操作 | 上报架构不兼容阻断并披露调用方，严禁静默跳过。能力改走 Go 运行时或标准库 |
| `leaf-first-or-inline` | `has-call` | 列出 CALL 目标。同包计算型叶函数自底向上先迁，或在单个 C 编译单元内联。跨包或运行时回调须人工拆解，不得把 CALL 换成 RET |
| `platform-primitive-map` | 屏障与时钟计数读取 | 按行内列出的 `atoms/isa-mapping.csv` 行映射，保留各行的条件告警。计数器刻度既不是周期也不是纳秒 |
| `cpu-probe-in-go` | CPU 能力探测 | 留在 Go 里读 HWCAP 或运行时能力 |
| `admission-review` | `no-repo-caller` 一类准入过滤 | 不是编译阻断。放宽分析范围或人工核对后再决定，不得据此放弃目标 |

特权指令先于范围原因判定：分析器只报第一个范围原因，带 `SYSCALL` 的桩函数可能先被记为 `has-call` 或 `no-go-declaration`。
