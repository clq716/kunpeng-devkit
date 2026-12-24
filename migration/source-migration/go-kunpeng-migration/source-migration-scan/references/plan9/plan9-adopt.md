# 库内核试跑与认定

库里的内核能否替换一个入口，由目标机上与 Go 参考的逐例对拍决定。函数名和指令特征只帮助阅读，不作为采用依据。

## 1. 何时使用

摘要里有 `Trial run` 行时先试跑，再读候选。以下入口不试跑，回执写明原因：

| 情形 | 处理 |
| :--- | :--- |
| 通道 A 已选定直出内核 | 按[三通道](plan9-channels.md)直接编译 |
| 源函数调用其他函数，或写 Go 指针 | 按[候选读法](plan9-brief-routes.md)写 C |
| 参数含带指针的结构体、`unsafe.Pointer`、映射或接口，或返回值超过两个 | 同上 |
| 没有获准的 Go 参考 | 先补参考，或用 `--reference <入口>=<函数>` 指定项目内同签名函数，可重复 |

具名类型、命名常量长度的数组、元素为数组或纯数值结构体的切片由提取器展平后照常试跑。`no-reference` 的 `reason` 会列出包内同签名函数，逐个读源码确认语义相同后才能指定。

## 2. 命令

[单包交付命令](plan9-deliver.md)会自动试跑，以下供单独诊断。在 ARM64 目标机执行，工作目录须在项目外：

```bash
python3 -B "$S/plan9_adopt.py" run --work-dir "$WORK_DIR" \
  --briefs "matching/$TARGET_SLUG/migration-briefs.json" --package "$PACKAGE" \
  --tree "$SOURCE_ROOT" --go "$PROJECT_GO" --plan "build/csrc/$PACKAGE/plan.json"
```

- `--entry` 只处理指定入口，可重复；`--march` 是允许使用的特性上限，默认 `armv8-a+simd`，确认目标机支持后才加 `+sve`。
- `--tree` 是能调用到 Go 参考的源码树，通常是原始源码；参考是已验证的标量 C 时改用 `$PROJECT_ROOT`。
- `shapes` 子命令只列出参数接得上的内核，不编译也不运行，可在任意机器执行。

## 3. 结果

标准输出是 JSON，每个入口另有回执 `build/adopt/<包>__<入口>/adopt.json`。

| `status` | 含义 | 下一步 |
| :--- | :--- | :--- |
| `adopted` | 全部契约内用例一致，已写出 C 源和计划区域 | 物化计划并做正式差分 |
| `no-match` | 没有接得上或行为一致的内核 | 看 `closest` 的首个反例，再走通道 B/C |
| `inconclusive` | 参考在多数用例上结果相同，分不出内核 | 换 `--seed` 重跑一次，仍分不出则写 C |
| `no-reference` | 参考缺失、编译失败或异常 | 按 `reason` 修复参考 |
| `skipped` | 不属于试跑范围 | 走原通道 |

回执里的附加字段须处理：

- `requires` 含 `exact-or-disjoint`：缓冲区部分重叠时内核与 Go 参考不同。核对全部调用方，把位置写进计划区域的 `caller_evidence`；正式差分把同一段文字传给 `--no-partial-overlap`。值为 `disjoint` 时两个参数同址也不同，须证明调用方总是传入不同的缓冲区，选项改用 `--no-overlap`；调用方确实原地使用时加 `--in-place` 重新试跑。证明不了就不采用。
- `boundary_differences`：元素取到类型极值时与参考不同，通常是溢出处理不同。对照源端语义确认哪一方正确，把依据写进计划入口的 `confirm.boundary_differences`，再决定是否采用。
- `constants`：内核的常数参数取了哪些值（移位数、初值、运算种类等），由对拍选出。`ambiguous_constants` 非空表示多组取值在矩阵内结果相同，对照源端立即数确认选中的一组，依据写进 `confirm.ambiguous_constants`。
- `closest`：参数接得上但行为不同的内核。只差一个常数时可作改写起点，按通道 B 写 C 并重新差分，禁止直接采用。

- `reference_panics`：这些输入让 Go 参考发生 panic，没有对照结果，常见于长度参数超过切片。核对全部调用方不会这样传，再把守卫和位置写进计划入口的 `differential.guaranteed`，正式差分据此传 `--guaranteed "n <= len(p)" <文件:行>`。

## 4. 接入计划

`--plan` 写入的区域如下，一个入口只有这一个区域：

```json
{"id": "whole", "region": "function", "source": "adopted-kernel", "asset": "<内核>", "tier": "<档位>",
 "receipt": "build/adopt/<包>__<入口>/adopt.json", "evidence": ["b000/i0"]}
```

`plan9_plan.py materialize` 核对回执、C 源摘要、资产摘要和目标特性。改过 C 源、资产或档位后须重新试跑，禁止手改回执。

认定只覆盖矩阵里的输入，不能代替后续步骤：仍须执行 `go_oracle.py verify`、包测试和性能对比。输出的 `verify` 是正式差分的参数，补上 `--work-dir`、`--tree "$PROJECT_ROOT"`、`--go`，把尖括号换成核对过的守卫和位置。

| 做法 | 判断 |
| :--- | :--- |
| 函数名与内核相同，跳过试跑直接写计划 | 错误：同名函数的常数、返回值和重叠约束可能不同 |
| 试跑失败后删掉失败用例再跑 | 错误：失败用例就是两者的差别 |
| `closest` 只差移位常数，改 C 后走正式差分 | 正确 |

## 5. 循环段

整个入口认定不了，但其中一段循环是常见运算（求和、前缀和、查找、极值）时，把这段循环单独试跑：

```bash
python3 -B "$S/plan9_adopt.py" segment --work-dir "$WORK_DIR" --package "$PACKAGE" --go "$PROJECT_GO" \
  --source "build/csrc/$PACKAGE/segments/loops.go" --signature "func runningSum(p []int32) int32"
```

1. 在 `loops.go` 里把每段循环写成独立函数，只用标准库，参数写成切片和数值，内容取自 Go 参考或已还原的语义。
2. 认定后得到 `segments/<函数>.h`。入口的 C 用 `#include` 引用，并调用 `kp_segment_<函数>`。
3. 输出的 `plan_region` 放进该入口计划的 `regions`，补 `region`（摘要里的循环编号）与 `evidence`，其余循环照常登记。

段函数写错时，内核只会与写错的段一致。入口必须用原始 Go 参考做正式差分，段回执不能代替。

## 6. 扩充资产

- 新内核在 `meta.json` 每个档位写 `symbol`（源文件里唯一的外部函数名），契约写明 `effects` 与 `alias`，即可参加试跑，不用改脚本。
- 算法相同、常数不同时，把常数改成内核的普通参数，并在 `meta.json` 的 `constants` 列出待试取值（`{"values": [0, 65535]}` 或 `{"range": [1, 24]}`），不要按常数复制内核。只用于参考层内核。
- 参数写法不同的接法（字节视图、长度来源、参数次序、原地运算共用指针）在 `assets/plan9-arm64/adapters/signature-views.json` 增加规则。
- 文本类输入在 `assets/plan9-arm64/tests/byte-vocabularies.json` 增加字母表。
- 新算子须来自至少两个独立项目，见[资产分层](plan9-asset-tiers.md)。
