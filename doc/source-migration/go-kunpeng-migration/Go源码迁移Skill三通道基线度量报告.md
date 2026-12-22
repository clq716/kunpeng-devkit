# Go 源码迁移 Skill 三通道基线度量报告

## 1. 元信息与口径

- 引擎指纹：`engine_sha256=38eb4ce752f4`。
- 数据来源：145 个产出匹配数据的项目，共 3202 条函数行，去重后 2489 个目标（按源文件内容摘要与符号去重，vendored 副本只计一次）；另有未生效构建变体 3333 条不进入匹配。
- 生成日期：2026-12-23。
- 重算方式：`report_channel_baseline.py` 用当前 Skill 的 `asset_registry.match_function` 逐行重算 `c_seed_route`、通道、一致性准入与范围外降级，不另写判定规则。
- 复算命令：`python3 -B migration/source-migration-test/go-kunpeng-migration-selftest/report_channel_baseline.py --run <结果目录> [--run <结果目录> ...] --out <本报告>`；结果目录由 `run_analysis_corpus.py --split dev|validation` 产生。函数行读取自该运行的 `matching/p*/migration-briefs.json`，通道与准入由本工具按当前 Skill 重算；摘要里已存的 `channel` 只用于第 5 节的口径一致性核对。
- 通道归属：`standard-kernel` 为通道 A；`go-pure-fallback`、`go-family-reference` 与 `upstream-c` 为通道 B；`c2plan9-isa-synthesize` 为通道 C。评审路线、`out-of-scope`、`hw-probe` 与冗余 x86 档位单独统计。

分运行对照：

| 运行目录 | 项目 | 函数行 | 去重目标 | A | B | C |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `run-fov2li73` | 87 | 2836 | 2130 | 112 | 68 | 786 |
| `run-63sri8_8` | 58 | 366 | 359 | 0 | 9 | 136 |

## 2. 主口径分布

| 口径 | 去重目标 | 函数行 |
| :--- | :--- | :--- |
| 通道 A：`standard-kernel` | 112 | 149 |
| 通道 B：`go-family-reference` | 77 | 118 |
| 通道 C 候选：`c2plan9-isa-synthesize` | 922 | 1169 |
| 单独统计：`review-control-flow` | 126 | 159 |
| 单独统计：`review-symbol-address` | 27 | 34 |
| 单独统计：`out-of-scope` | 1110 | 1432 |
| 单独统计：`hw-probe` | 91 | 117 |
| 单独统计：`skip-redundant-x86-tier` | 24 | 24 |

可实施目标共 1111 个：通道 A 112（10.1%），通道 B 77（6.9%），通道 C 922（83.0%）。
评审路线 153 个目标待补证后再归通道。

## 3. 二次拆桶

### 3.1 通道 B 与通道 C 候选的参考构成

| 桶 | 去重目标 | 函数行 |
| :--- | :--- | :--- |
| 含分派同族 Go 参考，准入通过（伪孤岛） | 77 | 118 |
| 含分派同族 Go 参考，判为语义分歧 | 72 | 81 |
| 只有续写等非同族参考 | 185 | 273 |
| 没有任何参考（真孤岛） | 665 | 815 |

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

### 4.1 同族参考的一致性分级

| 分级 | 函数行 |
| :--- | :--- |
| bit-exact | 109 |
| float-ulp | 9 |
| semantic-mismatch | 81 |

三项静态核对的结论分布：

| 核对项 | 结论 | 函数行 |
| :--- | :--- | :--- |
| call_guards | alternate | 112 |
| call_guards | domain-restricted | 61 |
| call_guards | continuation | 17 |
| call_guards | unknown | 9 |
| side_effects | match | 150 |
| side_effects | mismatch | 40 |
| side_effects | unknown | 9 |
| signature | compatible | 107 |
| signature | incompatible | 65 |
| signature | adapter | 19 |
| signature | unknown | 8 |

### 4.2 通道 C 候选的规模与指令集

| 指令数 | 去重目标 |
| :--- | :--- |
| ≤200 | 705 |
| 201–499 | 91 |
| ≥500 | 126 |

| ISA 标签 | 去重目标 |
| :--- | :--- |
| AVX2 | 410 |
| SCALAR | 228 |
| SSE | 216 |
| AVX512 | 147 |
| BMI | 131 |
| ATOMIC_LOCK | 70 |
| AES_CRYPTO | 66 |
| CRC32 | 14 |

### 4.3 只读表（抽样 1193 个通道 C 函数）

| 已解码的静态表长度（字节） | 张数 |
| :--- | :--- |
| 1 | 15 |
| 2 | 13 |
| 4 | 15 |
| 8 | 84 |
| 10 | 14 |
| 16 | 210 |
| 17 | 5 |
| 32 | 157 |
| 40 | 1 |
| 48 | 24 |
| 64 | 47 |

- 读取了静态符号但未解码出表的站点 211 处：表长超过当前解码上限或不是只读数据，是步骤 5.3 表扩容规模的上界。
- 读取非静态全局符号的站点 34795 处：绝大多数是普通全局变量，跨函数只读表需要步骤 5.3 的跨函数支持。

## 5. 口径一致性

- 摘要里带有已存通道的函数行 0 条，其中与重算通道不一致的 0 条。已存通道由产出该运行的 `plan9_match.py` 写入；旧运行没有这个字段时不参与核对。

## 6. 未验证范围

- 一致性分级是静态核对（签名、经参数的写回、调用守卫），等价由差分检验确认；探针定级尚无回执可读。
- 仓库根目录已不存在的项目只能用摘要里截断的 Go 片段核对写回，相应结论记为 `unknown`。
- 未生效构建变体与评审路线不参与通道归属，其规模只作对照。
