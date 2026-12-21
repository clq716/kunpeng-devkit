# plan9-analyzer

独立分析 Go 项目中的 AMD64 Plan 9 汇编。L0 提取指令与控制流，L1 计算寄存器、标志和内存效果，L2 识别行为，L3 识别循环、访存及区域模式。ARM64 对端用于核对包内声明和文件选择。工具仅输出源端证据。

需要 Python 3.9+。本机首次构建提取器需要 Go 1.23+。提取器源码及依赖位于 `src/plan9-cfg/`，默认离线构建。只重放已有 CPG 无须安装 Go。

## 准备与判定

以下命令从工具目录执行。把项目路径、项目 Go 和构建 Go 换成本机路径。工作目录必须位于项目外。

```bash
PROJECT=/path/to/go-repo
WORK=/tmp/plan9-work
BUILD_GO="$(command -v go)"
PROJECT_GO="$BUILD_GO"
python3 -B plan9_analyzer.py version
python3 -B plan9_analyzer.py prepare --project-root "$PROJECT" --work-dir "$WORK" --build-go "$BUILD_GO"
python3 -B plan9_analyzer.py classify --project-root "$PROJECT" --work-dir "$WORK" --build-go "$BUILD_GO"
```

`version` 返回分析规则数量、`assets_sha256`、`engine_sha256` 和运行环境。`prepare` 校验构建输入后返回提取器的 `binary` 路径。`classify` 按构建条件判定两端的生效文件，可重复传 `--file` 缩小范围。判定失败的文件列在 `reasons`，不得视为未生效。

## 分析单包或显式输入

```bash
EXTRACTOR="$WORK/build/plan9-cfg/plan9-cfg"
python3 -B plan9_analyzer.py analyze --project-root "$PROJECT" --work-dir "$WORK" \
  --project-go "$PROJECT_GO" --extractor "$EXTRACTOR" --package-dir . --tag root --save-cpg
```

`--package-dir` 使用相对项目根的目录，根包为 `.`。只选该包内当前生效的 AMD64 源及 ARM64 对端。共享汇编、构建条件不明、缺少有效 AMD64 源或提取期间文件变化都会中止。不要读取失败前留下的旧索引。

显式模式可重复传 `--amd64` 和 `--arm64`，不得同时传 `--package-dir`。需要补充其他包的帧或头文件布局时，可重复传 `--layout-dir`，仅补充布局，不选择额外汇编。

```bash
python3 -B plan9_analyzer.py analyze --project-root "$PROJECT" --work-dir "$WORK" \
  --project-go "$PROJECT_GO" --build-go "$BUILD_GO" --tag explicit --save-cpg \
  --amd64 pkg/func_amd64.s --arm64 pkg/func_arm64.s
```

`--extractor` 指向已准备好的程序，跳过构建。省略时用 `--build-go` 指定构建启动器，默认从 PATH 查找。项目约束版本以 `--go-version` 为准，其次按 `--project-go` 查询。两者都省略时，自动构建使用构建版本，预构建提取器则查询 Go 启动器。跨版本分析应显式指定项目版本。

`--tags`、`--amd64-level` 和 `--cgo` 必须与实际项目构建一致。`--baseline-tag` 默认 `noasmtest`，传空串关闭基线标签。

## 输出与重放

默认在 `<work-dir>/analysis/<tag>/` 发布 `index.json`、`briefs.json` 和 `briefs.md`。指定 `--save-cpg` 时同时发布 `cpg.json`。使用 `--out-dir` 可直接指定输出目录。未选择包或显式文件时，按构建约束从项目发现 AMD64 源。

```bash
python3 -B plan9_analyzer.py analyze --project-root "$PROJECT" --work-dir "$WORK" \
  --out-dir "$WORK/all" --save-cpg
OUT="$WORK/analysis/root"
python3 -B plan9_analyzer.py analyze --cpg "$OUT/cpg.json" --summary-only
python3 -B plan9_analyzer.py query --cpg "$OUT/cpg.json" --function pkg.Fn --region body --json
python3 -B plan9_analyzer.py render-cfg --input "$OUT/cpg.json" --output "$WORK/cfg.md"
```

索引及快速摘要采用 `schema_version=2`。按索引中每个函数的 `directory` 读取 `function.json`、`semantics.jsonl`、`dataflow.jsonl`、`facts.jsonl`、`regions.json`、`relations.json`、`gaps.json`、`coverage.json`、`summary.json` 与 `lifted.txt`。按当前索引核对摘要及 CPG 的校验值。

`--summary-only` 只向标准输出写摘要，不能与 `--save-cpg` 合用。重放时传 `--project-root` 会复核构建条件和源码，省略则仅使用图内信息。`query` 接受函数名或 ID，可重复传 `--region`。

## 批量分析及规则审查

```bash
python3 -B plan9_analyzer.py batch --corpus-root /path/to/corpus --out-dir "$WORK/batch" --jobs 4 --audit
python3 -B plan9_analyzer.py audit graph
python3 -B plan9_analyzer.py audit impact --node rule:indexed-read-before-write
python3 -B plan9_analyzer.py audit gaps --analysis-dir "$OUT"
```

`--corpus-root` 支持平铺项目和 `owner/repo` 目录。`--project-list` 可读取每行一个项目的清单，相对路径要求同时指定 `--corpus-root`。可用 `--project` 或 `--projects` 筛选项目，重名时需指定完整项目标识。

`projects.csv` 和 `summary.json` 汇总逐项目状态、可达操作、直接缺口、传播根因及未知关系。每个可达操作只计入一个最高层级，`L1`、`L2`、`L3` 与 `unknown` 之和等于 `reachable_ops`。指定 `--audit` 时，另写规则归因报告 `audit.json`。
