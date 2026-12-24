---
status: current
covers:
  - scripts/plan9-analysis/plan9-cfg/analyze.py
  - scripts/plan9_match.py
verified: ef740ee4
---
# Go Plan 9 amd64 静态分析测试

在仓库根目录使用 Bash、Linux、Python 3.9+、Go 1.23+。工作目录放在项目外。首次离线编译提取器，不执行待测项目。参见[字段](AMD64静态分析工具设计.md)和[缺口与分层验收](AMD64资产缺口与分层验收.md)。

## 1. 准备输入
有项目时设置 `PROJECT_ROOT="$(realpath /path/to/go/project)"`，保留同包 Go 代码和构建约束。也可使用合成样本。

```bash
PROJECT_ROOT="$(mktemp -d)"
printf '%s\n' 'package sample' 'func Probe(src *uint32, table *uint16) uint64' > "$PROJECT_ROOT/probe.go"
cat > "$PROJECT_ROOT/probe_amd64.s" <<'ASM'
#include "textflag.h"
TEXT ·Probe(SB), NOSPLIT, $0-24
 MOVQ src+0(FP), AX
 MOVQ table+8(FP), BX
 XORL DX, DX
 CRC32L (AX), DX
 ANDL $4095, DX
 MOVWQZX (BX)(DX*2), R8
 MOVW DX, (BX)(DX*2)
 MOVQ R8, ret+16(FP)
 RET
ASM
```

## 2. 分析项目
```bash
S="$PWD/migration/source-migration/go-kunpeng-migration/scripts"
A="$S/plan9-analysis/plan9-cfg/analyze.py"
WORK_DIR="$(mktemp -d)"
TAG=probe
python3 -B "$A" --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --tag "$TAG" --scope all --save-cpg --build-go "$(command -v go)"
python3 -B "$S/plan9_match.py" --work-dir "$WORK_DIR" --analysis-dir "analysis/$TAG" --project-root "$PROJECT_ROOT"
CPG="$WORK_DIR/analysis/$TAG/cpg.json"
BRIEFS="$WORK_DIR/matching/$TAG/migration-briefs.json"
```

两步各有自己的输出。第一步写 `analysis/<tag>/`，是源端事实。第二步写 `matching/<tag>/`，是资产绑定、候选、剩余操作和迁移路线。合成样本没有 Go 调用方，默认的 `--scope repo-callstack` 会把它列入 `out_of_scope`，`functions` 为空，所以这里传 `--scope all`。真实项目用默认值。

只做批量筛查时，在第一条命令后加 `--summary-only`，并去掉 `--save-cpg`。也可用 `--cpg "$CPG"` 代替 `--project-root "$PROJECT_ROOT"` 回放既有图。仍校验传入源码及构建上下文，首次读源码仍需准备 Go 提取器。无需在正式迁移前重复跑摘要。

- 核对 `mode=summary`，以 `function_id` 对照同版本 `index.json` 的生效函数和缺口数。绑定、骨架和整核选择只在第二步的 `migration-briefs.json` 里。
- 此模式不发布索引和明细。预先存在的报告应保持原样，禁止拿它们代表本次结果。构建条件不明、缺依赖或无生效函数时保留诊断。正式计划仍须重新读取当前阶段的 CPG、摘要与区域证据。

- 默认发现两类候选：文件名按下划线分隔后含 `amd64` 分量的 `.s`，以及无架构分量、按两端真实探针布尔准入的 `.s`（amd64 端生效且 arm64 端未生效）。判定由提取器用真实 `go/build` 上下文一次批量完成，三个探针各判一次；压缩归属仅作诊断输出，不作准入。`!arm64`（amd64 生效、arm64 缺失）与 `amd64 || 386` 是迁移对象并纳入；`!amd64`、`amd64 || arm64`、无约束通用文件、纯 arm64 与 `amd64foo` 子串不进入清单。该判定只覆盖本次 amd64 对 arm64 的架构对：`amd64 || 386` 也会纳入，但对 386 等其他架构同样生效，不声称全球独占；构建条件（`--go-version`、`--tags`、`--amd64-level`、`--cgo`）改变后需重扫复判。判定失败的候选（约束缺损、跨工具链无法核实的 goexperiment）不进清单，在输出的 `constraint_diagnostics` 中列出文件与原因；全部候选判定失败时报错信息同样列出。带 `import "C"` 的候选另按开启 cgo 的 linux/arm64 实际两端重判：`linux && cgo`、`!amd64` 生效的源不会因关闭 cgo 的默认探针被漏掉，`!arm64` 与 ignore 仍排除；`analyze.py --help` 的构建参数与上述判定共用同一上下文，非默认配置的结论以 `constraint_context` 为准，不得当作已覆盖。文件名分量候选的清单与旧版完全一致。跳过隐藏项、下划线开头的项和 `vendor`、`testdata` 目录。加 `--amd64 pkg/code.s` 改为显式选择，可重复，且不触发默认发现。
- 构建条件用 `--go-version go1.23 --tags tag1,tag2 --amd64-level 3 --cgo` 按需调整。检查 `index.json` 的 `build_context`、`inactive`、`diagnostics`、`host_diagnostics`，避免把未生效代码算进漏识别。
- `--baseline-tag` 指定纯 Go 基线构建的负向标签，默认 `noasmtest`，传空串关闭，与 `run.py` 共用同一默认值。基线构建下生效的 Go 文件进入 `index.json` 的 `go_source_sha256`，`build_context.baseline_tag` 记录实际取值。
- 加 `--function Probe --tag single` 仅导出一个函数，后续命令改用 `TAG=single`。重名时从错误返回的 `candidates` 选完整 ID。切换项目、标签或资产版本时使用新目录或新 tag。
- 退出码非零时查看错误信息，勿沿用旧结果。退出码 0 时仍须检查 `partial`，先读 `briefs.md`，再按下列检查定位函数。

## 3. 检查覆盖和证据
```bash
python3 -B - "$WORK_DIR" "$TAG" <<'PY'
import json, sys
from pathlib import Path
facts, target = (Path(sys.argv[1]) / name / sys.argv[2] for name in ("analysis", "matching"))
def load(path): return json.loads(path.read_text(encoding="utf-8"))
def rows(path):
    with path.open(encoding="utf-8") as f: yield from map(json.loads, f)
index = load(target / "index.json")
assert len(index["functions"]) == index["function_count"] > 0
for fn in index["functions"]:
    d, m = facts / fn["directory"], target / fn["directory"]
    print(fn["function_id"], m, fn["status"], fn["gaps"], fn["bound_assets"])
    assert load(m / "summary.json") == fn and load(d / "relations.json")["spent"] == fn["relation_work"]
    c = load(m / "coverage.json")
    ids = [op["id"] for op in rows(d / "semantics.jsonl")]
    ops = set(ids)
    rest = [i for r in load(m / "residuals.json") for i in r["operations"]]
    assert c == fn["coverage"] and set(rest) <= ops
    assert len(ids) == len(ops) == c["reachable"] == sum(c["highest_level"].values())
    assert len(rest) == len(set(rest)) == c["residual"] == len(ops) - c["bound"]
    assert all(set(f["operations"]) <= ops for f in rows(d / "facts.jsonl"))
    assert len(load(d / "gaps.json")) == fn["gaps"]
PY
```

| 检查场景 | 应看到的结果 |
|---|---|
| 合成样本 | 9 条可达操作。命中 `masked-crc32c-update`，哈希及掩码绑定 `hash_ops.kp_hash4_crc32c`，`required_loads` 保留 32 位读。16 位表读写留在剩余 7 条中 |
| 将合成样本的清零替换为 `MOVL $1, DX` 并重跑 | 零初值条件不满足，不能绑定上述原语 |
| 掩码后插入 `SETEQ R9` | 标志位仍被使用，`pending_bindings` 给出 `shared-output`。`bindable` 为空，原语在 `manual_candidates`，10 条操作全部保留 |
| 旋转、字节交换或宽乘的站点参数、读位置与结果都已证实 | 对应原语的 `bindings` 为空，`advisory_sites` 列出站点、参数与结果，不进 `bindable` 与 `manual_candidates`，剩余段保持连续。标志仍被使用时 `advisory_sites` 为空，原因在 `pending_bindings` |
| 在样本同包 Go 文件增加 `var Selected = Probe` | `migration-briefs.json` 的 `function_value_uses` 指向初始化文件和行号 |
| 汇编及其无体声明带 `!noasmtest`，同包另有 `//go:build !amd64 \|\| noasmtest` 的同名 Go 实现 | `pure_go_fallback` 指向该实现，`fallback_status.verdict` 为 `located`。这只说明可以构造差分对照，独立性与输出等价仍须实测 |
| 入口只有调用后的 Go 续写 | 续写函数以 `post-call-logic` 角色列在 `go_references`，`pure_go_fallback` 为空，`fallback_status.reasons` 写明原因 |
| 同名实现只在 `arm64` 或其他标签下生效 | 列在 `other_build_implementations` 并写明所需条件，不进入 `go_references` 与回退 |
| 基线构建里有多个同名实现，或一条无体声明对应两个同名汇编入口 | `pure_go_fallback` 为空，原因分别为 `ambiguous-baseline` 与 `no-unique-go-declaration` |
| 经两层包装才找到有基线实现的调用方 | 该基线以 `wrapper-baseline-counterpart` 列出，带 `chain` 逐跳的调用点与守卫，不充当入口基线 |
| 同入口基线与受管绑定并存 | `migration_route` 按原有条件选择，`c_seed_route` 为 `go-pure-fallback` 并带文件与行号；`Proven bindings`、`Advisory sites`、`Local coverage` 各占一行 |
| 去掉受管站点，只剩已证实的标量旋转 | `bindable` 为空，没有 `primitive:` 路线；`c_seed_reason` 与去掉之前逐字相同 |
| 只有调用后的 Go 续写和通用向量指令信号 | `c_seed_route` 为 `c2plan9-isa-synthesize`，原因以 `No algorithm reference` 开头并把续写列为阅读线索；`suggested_routes` 没有 `skeleton:`，`matched_operator` 为空，`Candidate display` 写明隐藏的弱提示数 |
| 同名骨架要求至少 32 位表项，源函数是 16 位表 | `Key conflicts` 列出该骨架与 `table width [16] bits`，`matches.json` 保留反证 |
| 掩码前把中间 CRC 另存一份 | 函数级 `pending_bindings` 列出原语、`shared-output` 与被共享的值，原语在 `manual_candidates` |
| 同文件有基础档与 `AVX512` 档两个变体，另有 `safe`、`unsafe` 两个语义变体 | `AVX512` 档的两个路线字段都是 `skip-redundant-x86-tier`；`safe`、`unsafe` 各自独立；`match --brief-json` 对完整文档给出相同结论 |
| 旧摘要只有 `pure_go_fallback` 而没有 `fallback_status` | `match --brief-json` 不选 `go-pure-fallback`，原因保留文件与函数名并写明 `re-extract`；绑定结论不变 |
| 篡改摘要里的路线、已选内核、绑定或变体角色后复算 | 每行结论与未篡改时相同；打乱 `briefs` 顺序或重复运行，输出逐字节相同 |
| 缺少 Go 声明或调用效果未知 | 查看 `gaps.json`，分别查找 `missing-or-incomplete-go-frame` 和 `call-effects-require-summary`，不应选中整函数内核 |
| 真实项目的间接写入 | 从 `function.json` 的 `sinks.state_writes` 追溯操作 ID。核对参数来源、读改写旧值和字段间接读取。来源不明须保留缺口 |
| 结果槽只写了一部分，或写入从槽中间越过末端 | `function.json` 的 `observable.exits[].missing` 列出未写全的槽，`partial_writes` 给出对应的写回指令与槽内区间，`oversized` 列出越界的写回 |
| 仅识别到 L1、L2 或 L3 | `residuals.json` 仍包含这些操作。检查 `matches.json` 的不适用条件、证据站点和参数，避免用候选数量代替覆盖率 |
| 汇编使用参数宏或重复宏 | `cpg.json` 的函数带 `macro_templates`、`macro_calls`，展开出的指令带 `macro_id`。按[宏来源字段](AMD64宏来源字段.md)核对归属，无宏的函数没有这些字段 |
| 读经 `LEAQ 8(AX), BX` 后访问 `(BX)`，写用 `8(AX)`；或索引经 `INCQ` 步进、比例不变 | 两者按本块归约后的同一地址或相邻区间比较：`relations.json` 的 `memory_relation` 为 proven，中间只写相邻字节时 `memory_stable` 为 proven。归约只在本块内进行，合流值与跨块定义各自作为独立符号，跨块的同轮同址保持未决；跨轮的稳定性仍是否证或未决，见[关系规范](AMD64语义关系与资产.md) |

## 4. 复测与定位
已有阶段 4 的 CPG 时，运行 `python3 -B "$A" --cpg "$CPG" --work-dir "$WORK_DIR" --tag replay --scope all`。加 `--project-root "$PROJECT_ROOT"` 后先核对构建配置与本次 `--go-version`、`--tags`、`--amd64-level`、`--cgo`、`--baseline-tag` 一致，再核对项目头文件、入口汇编、主构建与基线构建读取过的 Go 源码摘要，以及含生效汇编的包目录当前的 Go 文件集。任一不符即报错并要求重新提取。

| 重放前的改动 | 报错 |
|---|---|
| 修改基线构建下的 Go 源码 | `go_source_sha256 changed` |
| 新增或删除 Go 文件 | `Go file set of package ... changed` |
| 换基线标签、项目标签或架构等级 | `CPG build context differs from the requested options` |
| 修改只在其他架构或标签下生效的 Go 文件 | `Go source of package ... changed` |

旧 CPG 没有包文件集记录时，配置了基线标签就只能重新提取。去掉 `--project-root` 仅按原图证据展示，入口基线留空并标注 `legacy-graph`。

先核对角色、位宽和合流值，再看 `relations.json` 的 `verdicts` 与 `unknown`。对照 `facts.jsonl` 的 `operations`、`sources` 找证据。用 `matches.json` 区分行为命中、兼容性、待核条件和实际绑定。

`python3 -B "$S/asset_registry.py" match --brief-json "$BRIEFS"` 按事实复算每行的路线、参考、绑定、候选与变体角色，结论须与 `migration-briefs.json` 一致。传入完整文档才有变体结论；单行或缺成员时不给出跳过。

脚本或资产变更后校验三库、运行外置定向与全量回归。无外置环境时可独立执行第 1 至 3 节。

```bash
python3 -B "$S/asset_registry.py" validate --strict
T=migration/source-migration-test/go-kunpeng-migration-selftest
python3 -B -m pytest -q --no-header -p no:cacheprovider "$T"/testcases/test_scripts/test_{analysis_*,crc_primitive_isa}.py
python3 -B "$T/run_all.py" --stage all --report-dir "$WORK_DIR/regression"
```

## 5. 固定语料复测
使用 Python 3.10+、已有 `analysis_corpus/v1` 和基线。先开发后验证，保持工具链和参数一致。勿使用 `--record-baseline`。详见[资产维护](AMD64静态分析资产维护.md)。

```bash
T=migration/source-migration-test/go-kunpeng-migration-selftest
python3 -B "$T/run_analysis_corpus.py" --split dev --jobs 4 --work-dir "$HOME/Workspace/plan9-analysis-results"
python3 -B "$T/run_analysis_corpus.py" --split validation --jobs 4 --work-dir "$HOME/Workspace/plan9-analysis-results"
```

查 `summary.json`，确认 `lost`、`changed_origin`、`newly_unsupported` 为零。比较 `paired_delta` 中的 `unknown_rate`、`bound_rate`、`full_kernels`。另查每条 `c2plan9-primitive` 路线须有原语绑定，逐站点核实覆盖变化和预算耗尽。
