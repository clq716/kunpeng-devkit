---
status: report
tested: a8427d43
---
# Go 源码迁移 Skill 三通道基线度量报告

> 数据早于试跑认定（`plan9_adopt.py`）。这里的通道 A 只含静态匹配，不能代表现在免写 C 的比例。

## 1. 元信息与口径

- 基线关系：本报告是三通道占比的唯一权威基线，按 `c_seed_route` 重算，跨构建孪生自收口修补 WP3 起计入通道 B。《三通道覆盖实测报告》是阶段二的首次度量，通道 B 只算已定位的入口基线与上游 C，孪生另作设计上限核算，只作历史对照。两份报告的分母相同（去重目标与可实施目标），差值来自通道 B 的口径。
- 快照口径：冻结语料的快照只保存汇编、同目录 Go 文件、头文件与根 `go.mod`，不含 `.c`，`upstream-c` 路线在本语料上恒为 0，不代表真实项目里没有上游 C。
- 引擎指纹：`engine_sha256=7e47c19bc9ca`。
- 数据来源：145 个产出匹配数据的项目，共 3202 条函数行，去重后 2489 个目标（按源文件内容摘要与符号去重，vendored 副本只计一次）；另有未生效构建变体 3333 条不进入匹配。
- 生成日期：2026-12-23。
- 重算方式：`report_channel_baseline.py` 用当前 Skill 的 `asset_registry.match_function` 逐行重算 `c_seed_route`、通道、一致性准入与范围外降级，不另写判定规则。
- 复算命令：`python3 -B migration/source-migration-test/go-kunpeng-migration-selftest/report_channel_baseline.py --run <结果目录> [--run <结果目录> ...] --out <本报告>`；结果目录由 `run_analysis_corpus.py --split dev|validation` 产生。函数行读取自该运行的 `matching/p*/migration-briefs.json`，通道与准入由本工具按当前 Skill 重算；摘要里已存的 `channel` 只用于第 5 节的口径一致性核对。
- 通道归属：`standard-kernel` 为通道 A；`go-pure-fallback`、`cross-build-baseline`、`go-family-reference` 与 `upstream-c` 为通道 B；`c2plan9-isa-synthesize` 为通道 C。评审路线、`out-of-scope`、`hw-probe` 与冗余 x86 档位单独统计。

分运行对照：

| 运行目录 | 项目 | 函数行 | 去重目标 | A | B | C |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `run-w4s4xdww` | 87 | 2836 | 2130 | 112 | 241 | 613 |
| `run-121vbibn` | 58 | 366 | 359 | 0 | 50 | 95 |

## 2. 主口径分布

| 口径 | 去重目标 | 函数行 |
| :--- | :--- | :--- |
| 通道 A：`standard-kernel` | 112 | 149 |
| 通道 B：`cross-build-baseline` | 224 | 318 |
| 通道 B：`go-family-reference` | 67 | 99 |
| 通道 C 候选：`c2plan9-isa-synthesize` | 708 | 870 |
| 单独统计：`review-control-flow` | 126 | 159 |
| 单独统计：`review-symbol-address` | 27 | 34 |
| 单独统计：`out-of-scope` | 1110 | 1432 |
| 单独统计：`hw-probe` | 91 | 117 |
| 单独统计：`skip-redundant-x86-tier` | 24 | 24 |

可实施目标共 1111 个：通道 A 112（10.1%），通道 B 291（26.2%），通道 C 708（63.7%）。
评审路线 153 个目标待补证后再归通道。

## 3. 二次拆桶

### 3.1 通道 B 与通道 C 候选的参考构成

| 桶 | 去重目标 | 函数行 |
| :--- | :--- | :--- |
| 其他构建下的同签实现，准入通过（跨构建对照） | 224 | 318 |
| 含跨构建同签实现，判为语义分歧 | 97 | 100 |
| 含分派同族 Go 参考，准入通过（伪孤岛） | 67 | 99 |
| 含分派同族 Go 参考，判为语义分歧 | 42 | 48 |
| 只有续写等非同族参考 | 137 | 188 |
| 没有任何参考（真孤岛） | 432 | 534 |

### 3.2 `out-of-scope` 与 `hw-probe` 的起因

| 起因 | 去重目标 | 函数行 |
| :--- | :--- | :--- |
| `no-go-declaration` | 335 | 412 |
| `exported-no-repo-caller` | 242 | 387 |
| `has-call` | 204 | 264 |
| `incomplete-go-frame` | 137 | 150 |
| `no-repo-go-caller` | 96 | 118 |
| `hw-probe` | 91 | 117 |
| `x86-system-primitive` | 81 | 84 |
| `function-value-only` | 15 | 17 |

按受控降级路径归类：

| 降级路径 | 去重目标 | 函数行 | 性质 |
| :--- | :--- | :--- | :--- |
| `arch-incompatible` | 161 | 182 | 阻断：没有 ARM64 用户态对应物 |
| `leaf-first-or-inline` | 178 | 235 | 同包辅助调用：先迁叶函数或内联 |
| `platform-primitive-map` | 14 | 17 | 屏障与时钟读取：查指令映射表 |
| `cpu-probe-in-go` | 79 | 102 | CPU 探测留在 Go |
| `admission-review` | 769 | 1013 | 准入过滤：不是编译阻断 |

`has-call` 与 `x86-system-primitive` 合计 285 个目标实际阻断分析；`exported-no-repo-caller` 与 `no-repo-go-caller` 合计 338 个是准入契约挤出的潜在目标。

## 4. 附加抽样

### 4.1 Go 参考（同族与跨构建）的一致性分级

| 分级 | 函数行 |
| :--- | :--- |
| bit-exact | 390 |
| float-ulp | 27 |
| semantic-mismatch | 148 |

静态核对的结论分布（同族参考三项，跨构建孪生以转发汇编核对代替调用守卫）：

| 核对项 | 结论 | 函数行 |
| :--- | :--- | :--- |
| assembly_forwarding | clear | 404 |
| assembly_forwarding | mismatch | 14 |
| call_guards | alternate | 104 |
| call_guards | domain-restricted | 24 |
| call_guards | continuation | 10 |
| call_guards | unknown | 9 |
| side_effects | match | 433 |
| side_effects | mismatch | 116 |
| side_effects | unknown | 16 |
| signature | compatible | 515 |
| signature | incompatible | 42 |
| signature | unknown | 8 |

### 4.2 通道 C 候选的规模与指令集

| 指令数 | 去重目标 |
| :--- | :--- |
| ≤200 | 523 |
| 201–499 | 75 |
| ≥500 | 110 |

| ISA 标签 | 去重目标 |
| :--- | :--- |
| AVX2 | 342 |
| SSE | 183 |
| SCALAR | 153 |
| AVX512 | 118 |
| BMI | 104 |
| AES_CRYPTO | 62 |
| ATOMIC_LOCK | 27 |
| CRC32 | 14 |

### 4.3 只读表（抽样 894 个通道 C 函数）

| 已解码的静态表长度（字节） | 张数 |
| :--- | :--- |
| 1 | 15 |
| 2 | 13 |
| 4 | 15 |
| 8 | 84 |
| 10 | 14 |
| 16 | 207 |
| 17 | 5 |
| 32 | 134 |
| 48 | 24 |
| 64 | 18 |

- 读取了静态符号但未解码出表的站点 97 处：表长超过当前解码上限或不是只读数据，是步骤 5.3 表扩容规模的上界。
- 读取非静态全局符号的站点 33800 处：绝大多数是普通全局变量，跨函数只读表需要步骤 5.3 的跨函数支持。

## 5. 口径一致性

- 摘要里带有已存通道的函数行 1436 条，其中与重算通道不一致的 0 条。已存通道由产出该运行的 `plan9_match.py` 写入；旧运行没有这个字段时不参与核对。

## 6. 未验证范围

- 一致性分级是静态核对（签名、经参数的写回、调用守卫），等价由差分检验确认；探针定级尚无回执可读。
- 跨构建孪生与入口同名，只能按构建标签差分（`go_dual_build_diff.py`），不能同进程对拍；交付的 arm64 构建生效后，孪生的构建约束须收窄。
- 仓库根目录已不存在的项目只能用摘要里截断的 Go 片段核对写回，相应结论记为 `unknown`。
- 未生效构建变体与评审路线不参与通道归属，其规模只作对照。
