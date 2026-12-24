# 短输入与长输入

## 1. 哪些入口要看短输入

- 默认短输入与长输入同样重要，哈希、比较、查找一类小函数尤其如此。
- 校验、编解码、压缩处理整块数据，只按长输入裁定。匹配到的算子标了 `input_focus: long` 时自动这样处理。自写入口用 `--long-input <入口>=<依据>` 说明。
- 只看长输入的入口，64 字节以下的退化列入 `short_regressions`，不参与裁定，由 `gate` 在报告里披露。

## 2. 由交付命令加入长度判断

[单包交付命令](plan9-deliver.md)在目标机实测汇编与原 Go 实现。汇编在短输入上更慢时，它把原函数名留给 Go 侧的长度判断：

- 短输入走 `<入口>Short`，内容是原来的可移植实现。其余走 `<入口>Asm`。
- 长度写在 `*_arm64.go` 的 `<入口>Cutoff`。C 源和试跑回执都不变。
- 差分测带长度判断的函数，两侧都会覆盖。

`quick-verify` 仍报短输入退化时，取结果的 `cutoff.length`，用 `--cutoff <入口>=<长度>` 重跑交付命令。长度不由第一个切片决定时写成 `<入口>=<参数>:<长度>`，省略长度则重新实测。

| `action` | 处理 |
| :--- | :--- |
| `write-short` | 包内没有可用的 Go 实现，在 ARM64 文件里按同一签名写 `<入口>Short` |
| `fix-calibrate` | 按 `log` 修正实测失败的原因，或直接给出长度 |
| `tune-long-input` | 最长的实测长度上汇编也不比 Go 快，加长度判断没有用，先改进 C |

## 3. 手工接线的入口

```bash
python3 -B "$SKILL_DIR/scripts/go_oracle.py" cutoff --work-dir "$WORK_DIR" --tree "$PROJECT_ROOT" --go "$PROJECT_GO" \
  --package "$PKG_REL" --signature "<Go 签名>" --entry <汇编入口> --reference <Go 函数>
```

把 `length` 写进 Go 分派后登记 `--cutoff-applied`。结果为 0 表示不需要判断，为空表示长输入也没有变快。`quick-verify` 对只看长输入的入口传 `--long-input <包>:<入口>=<依据>`。

正例：查找函数在 10 字节时比 Go 慢、100 字节时更快，由命令加入长度判断。
反例：给哈希、比较、查找函数写 `--long-input` 来避开短输入退化；手改生成的 `.s` 加入长度判断。
