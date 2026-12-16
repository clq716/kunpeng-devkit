# Go Plan 9 amd64 静态分析测试

在本仓库根目录用 Bash 执行。准备 Linux、Python 3.9+、Go 1.23+，工作目录放在项目外。首次离线编译随附的 Go 提取器，不编译或执行待测项目。字段定义见[设计文档](AMD64静态分析工具设计.md)。

## 1. 准备输入

有真实项目时只需执行 `PROJECT_ROOT="$(realpath /path/to/go/project)"`，替换其中的路径。建议保留同包 Go 源码及其构建约束。没有项目时用下面的合成样本。

```bash
PROJECT_ROOT="$(mktemp -d)"
cat > "$PROJECT_ROOT/probe.go" <<'GO'
package sample
func Probe(src *uint32, table *uint16) uint64
GO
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
def load(path):
    return json.loads(path.read_text(encoding="utf-8"))
def rows(path):
    with path.open(encoding="utf-8") as f:
        yield from map(json.loads, f)
index = load(out / "index.json")
assert len(index["functions"]) == index["function_count"] > 0
for fn in index["functions"]:
    d = out / fn["directory"]
    print(fn["function_id"], d, fn["status"], fn["gaps"], fn["bound_assets"])
    assert load(d / "summary.json") == fn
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
| 合成样本 | 9 条可达操作。命中 `masked-crc32c-update`，仅哈希及掩码 2 条绑定 `hash_ops.kp_hash4_crc32c`。16 位表读写留在剩余 7 条中，整函数无选中内核 |
| 将合成样本的清零替换为 `MOVL $1, DX` 并重跑 | 零初值条件不满足，不能绑定上述原语 |
| 在合成样本掩码指令后插入 `SETEQ R9` | 标志位仍被使用。`matches.json` 中 `pending_bindings` 给出 `shared-output`，10 条操作全部保留 |
| 在样本同包 Go 文件增加 `var Selected = Probe` | `briefs.json` 的 `function_value_uses` 指向初始化文件和行号 |
| 缺少 Go 声明或调用效果未知 | 查看 `gaps.json`，分别查找 `missing-or-incomplete-go-frame` 和 `call-effects-require-summary`，不应选中整函数内核 |
| 真实项目的间接写入 | 从 `function.json` 的 `sinks.state_writes` 追溯操作 ID。核对参数来源、读改写旧值和字段间接读取。来源不明须保留缺口 |
| 仅识别到 L1、L2 或 L3 | `residuals.json` 仍包含这些操作。检查 `matches.json` 的不适用条件、证据站点和参数，避免用候选数量代替覆盖率 |

## 4. 复测与定位

已有阶段 4 的 CPG 时，运行 `python3 -B "$A" --cpg "$CPG" --work-dir "$WORK_DIR" --tag replay`。可加 `--project-root "$PROJECT_ROOT"` 核对已有文件摘要。更改源码、构建条件或新增文件后重新提取。

固定源码、选中文件、构建条件和工具版本。对比同一函数的事实、缺口、绑定和剩余操作。新增规则至少用一组正反例，另选一个不同项目检查误报。记录运行时间和峰值内存，单独统计首次前端构建时间。

先看失败发生在哪一层。角色或位宽错查 L1，组合遗漏查 `facts.jsonl` 的输入值 ID、基本块和关系，事实正确但算子没命中查 `matches.json` 的 `checks`、`unchecked` 和 `conflicts`。覆盖恒等式只能检出遗漏和重复，语义仍须对照独立预期。

首条命令校验三库及其分析模式引用。其余命令依赖本地外置自测目录和 pytest，修改脚本或资产后执行全量回归。无外置用例时仍可执行第 1 至 3 节。

```bash
python3 -B "$S/asset_registry.py" validate --strict
T=migration/source-migration-test/go-kunpeng-migration-selftest
python3 -B -m pytest -q --no-header -p no:cacheprovider "$T"/testcases/test_scripts/test_analysis_*.py
python3 -B "$T/run_all.py" --stage all --report-dir "$WORK_DIR/regression"
```
