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
A="$S/plan9-cfg/analyze.py"
WORK_DIR="$(mktemp -d)"
OUT="$WORK_DIR/analysis"
python3 -B "$A" --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --build-go "$(command -v go)"
```

- 默认递归选择文件名按下划线分隔后含 `amd64` 的 `.s`。跳过隐藏项、下划线开头的项和 `vendor`、`testdata` 目录。加 `--amd64 pkg/code.s` 改为显式选择，可重复。
- 构建条件用 `--go-version go1.23 --tags tag1,tag2 --amd64-level 3 --cgo` 按需调整。检查 `index.json` 的 `build_context`、`inactive`、`diagnostics`、`host_diagnostics`，避免把未生效代码算进漏识别。
- 加 `--function Probe --tag single` 仅导出一个函数，改用 `OUT="$WORK_DIR/analysis/single"`。重名时从错误返回的 `candidates` 选完整 ID。切换项目、标签或资产版本时使用新目录或新 tag。
- 退出码非零时查看错误信息，勿沿用旧结果。退出码 0 时仍须检查 `partial`，先读 `briefs.md`，再按下列检查定位函数。

## 3. 检查覆盖和证据
```bash
python3 -B - "$OUT" <<'PY'
import json, sys
from pathlib import Path
out = Path(sys.argv[1])
def load(path): return json.loads(path.read_text(encoding="utf-8"))
def rows(path):
    with path.open(encoding="utf-8") as f: yield from map(json.loads, f)
index = load(out / "index.json")
assert len(index["functions"]) == index["function_count"] > 0
for fn in index["functions"]:
    d = out / fn["directory"]
    print(fn["function_id"], d, fn["status"], fn["gaps"], fn["bound_assets"])
    assert load(d / "summary.json") == fn and load(d / "relations.json")["spent"] == fn["relation_work"]
    c = load(d / "coverage.json")
    ids = [op["id"] for op in rows(d / "semantics.jsonl")]
    ops = set(ids)
    rest = [i for r in load(d / "residuals.json") for i in r["operations"]]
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
| 在样本同包 Go 文件增加 `var Selected = Probe` | `briefs.json` 的 `function_value_uses` 指向初始化文件和行号 |
| 缺少 Go 声明或调用效果未知 | 查看 `gaps.json`，分别查找 `missing-or-incomplete-go-frame` 和 `call-effects-require-summary`，不应选中整函数内核 |
| 真实项目的间接写入 | 从 `function.json` 的 `sinks.state_writes` 追溯操作 ID。核对参数来源、读改写旧值和字段间接读取。来源不明须保留缺口 |
| 仅识别到 L1、L2 或 L3 | `residuals.json` 仍包含这些操作。检查 `matches.json` 的不适用条件、证据站点和参数，避免用候选数量代替覆盖率 |

## 4. 复测与定位
已有阶段 4 的 CPG 时，运行 `python3 -B "$A" --cpg "$CPG" --work-dir "$WORK_DIR" --tag replay`。可加 `--project-root "$PROJECT_ROOT"` 核对已有文件摘要。更改源码、构建条件或新增文件后重新提取。

先核对角色、位宽和合流值，再看 `relations.json` 的 `verdicts` 与 `unknown`。对照 `facts.jsonl` 的 `operations`、`sources` 找证据。用 `matches.json` 区分行为命中、兼容性、待核条件和实际绑定。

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
