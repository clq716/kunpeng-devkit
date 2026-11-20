# 问题台账（只记录，不修改 skill）

> 按首见测试版本累积。每条含：对象、现象、影响面、（可选）建议处置方向。
> 本台账是唯一的问题出口——skill 项目本身不做任何修改。

## 已知缺口（登记，非缺陷）

| 首见版本 | 对象 | 现象 |
|---|---|---|
| 20261124-1 | regions: f64-add-constant-neon / f64-multiply-constant-neon / bounded-code-concat-neon | 方言缺口：向量道 FPADD/FPMUL 与寄存器量变移 ushl 无 plan9 拼写，build-check 按 dialect-gap 跳过 |
| 20261124-1 | atoms CSV | 329/390 行含中文散文展开，语句级探测仅覆盖 ASCII-clean 语句（P1 扩展散文抽取） |
| 20261124-1 | regions 82 | 功能层测试为零（P1 经 cases.json 套件驱动 ~63 个；~19 个无套件记缺口） |
| 20261124-1 | optimizations/tests/ | cases.json + 4 渲染模板未被任何测试行使（P1 首次接入） |
| 20261124-1 | scripts 7 个 | migration_workspace / diff_test_gen / linked / migrate / tier_select / tests / verify_entries 完全未触达（P2 补） |
| 20261124-1 | provenance 漂移 5 处 | z6 轮模板修改使旧证据钉过期（dist-addr-decode-scalar、match-copy-chunk16-scalar、bounded-code-concat-neon、f64-add/multiply-constant-neon）——integrity 如实报告，按只记录政策不重钉 |

## P1 实测新发现（20261124-1）

| 对象 | 现象 |
|---|---|
| recipes/s2-cvtlz4/gen_mirror.py | 无 CLI 解析：`--help` 被当作位置路径参数（FileNotFoundError）；xfail 记录型断言在 testcases |
| recipes/zstd-seqfused/integrate.py | `--help` 崩溃（main 内 traceback）；xfail 记录型断言在 testcases |
| regions 78/82 | 无功能规格（region_specs 首批仅 4 族：u64-shift-left-zero / u64-highest / u64-lowest-set-index / u32-wrapped-range）——按"框架先行、逐步补充"登记为覆盖缺口 |
| integrate.py ×3 | `--help` 以 print+exit(1) 呈现横幅（非 argparse）——已按真实行为断言（横幅存在即通过） |
| P2 首轮 | scripts/plan9_sve_syntax.py | `known_spelling`/`lower_sve` 回退路径 NameError(_INLINE_FORMS)——purity-5 正则误伤；测试发现后已按授权回归修复单独提交恢复（登记追溯） |
| P2 | scripts 行覆盖 36.4% | 文件级 39/39 全触达（导入矩阵+进程内 main）；行级深度受限于识别器需 CPG 真实输入（经 fixtures 双引擎子进程行使，coverage 不跨进程计量）——方法论边界，登记 |
| P2 | plan9_word_audit.py 无 --help（位置参数 CLI） | 记录型 xfail |
| P2 | plan9_operators_scan.parse_scan 空入口块抛 UnknownShape | 记录型 xfail（假设 ≥1 条指令） |
| P3 | compress/fastgo match 首级输出全为 pending | 无 --proofs 输入时 match 只产提案（设计行为，auto-proof 步骤晋级）——记录为流程语义说明，非缺陷 |
| P3 | pid/gomonkey 零族命中 | 小标量 .s 无算子族形状——预期结果，非缺陷 |
