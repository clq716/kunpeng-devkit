# `plan9-analyzer`

面向 AMD64 Plan 9 汇编的独立静态分析工具。工具只使用 Python 标准库与离线 vendor 化的 Go 提取器（`plan9-cfg`），不依赖大模型、不发起网络请求、也不引用任何 Skill 目录或状态文件。

## 分层能力与运行模式

工具将源码与汇编分析分为两类运行模式：

1. **独立 L0-L3 模式（默认）**：无需外部映射库，执行 Go/Plan 9 CPG 提取、控制流与数据流重建、L0/L1 指令语义与副作用建模、L2 行为特征识别（67 条）、L3 访存与循环结构模式识别（60 条）、区域划分与无栈叶函数全函数核对（`recognition/`），输出逐函数 `summary.json`、`gaps.json`、`residuals.json`、`coverage.json`、`relations.json`、`lifted.txt`、`briefs.json` 与 `briefs.md`。
2. **可选 L0-L4 模式**：通过 `--target-assets <DIR>` 或环境变量 `PLAN9_TARGET_ASSETS` 传入外部目标映射资产目录（需包含 `atoms/`、`operators/`、`optimizations/`），在 L0-L3 结果之上额外执行原子/算子/内核匹配与绑定覆盖率统计。

## 目录结构

```text
tools/plan9-analyzer/
├── plan9_analyzer.py          # 统一 CLI 入口
├── README.md
├── assets/
│   └── plan9-analysis/        # L0-L3 静态分析规则与知识资产
│       ├── architecture/      # amd64 寄存器/字长/立即数规范
│       ├── instructions/      # ISA 语义与操作副作用表
│       ├── behaviors/         # L2 行为识别规则
│       ├── patterns/          # L3 算法与循环结构模式
│       ├── recognition/       # 信号、区域、全函数与外部调用规范
│       └── maintenance/       # gaps 归因与传播分类策略
└── src/
    ├── analyzer_common.py     # 路径注入与通用工具函数
    ├── asset_registry.py      # 可选外部 L4 资产加载与匹配
    ├── plan9_*.py             # L0-L3 ISA/数据流/区域/模式分析模块
    └── plan9-cfg/             # vendored Go 提取器（gasm-sdk）与报告管线
```

## 环境要求

- Python >= 3.9（仅标准库）
- Go >= 1.23（用于编译本地 vendored `plan9-cfg` 提取器；仅回放已有 `cpg.json` 时不需要 Go）

## 子命令说明

建议以 `python3 -B tools/plan9-analyzer/plan9_analyzer.py ...` 调用，避免在工具目录生成 `__pycache__`。

### 1. `version`：查看资产数量、摘要与运行环境

```bash
python3 -B tools/plan9-analyzer/plan9_analyzer.py version
python3 -B tools/plan9-analyzer/plan9_analyzer.py version \
  --target-assets migration/source-migration/go-kunpeng-migration/assets/plan9-arm64
```

### 2. `prepare`：预编译并缓存离线 `plan9-cfg` 提取器

```bash
python3 -B tools/plan9-analyzer/plan9_analyzer.py prepare \
  --project-root /path/to/go-repo \
  --work-dir /tmp/plan9-work
```

### 3. `classify`：按 Go 构建约束判定 `.s` 架构归属

```bash
python3 -B tools/plan9-analyzer/plan9_analyzer.py classify \
  --project-root /path/to/go-repo \
  --work-dir /tmp/plan9-work \
  --tags "" --amd64-level 1
```

### 4. `for-plan`：按包发布可重放 CPG、摘要与证据

面向按包串行迁移：自动选择包内生效的 amd64 源与 arm64 对端，在 `<work-dir>/analysis/<tag>/` 发布 `cpg.json`、`briefs.json`、`briefs.md` 与 `index.json`，不渲染 CFG。必须传 `--tag`，且 `--package-dir` 与 `--amd64` 至少给一个（两者互斥）。省略 `--extractor` 时自动构建或复用 `prepare` 缓存的提取器。

```bash
python3 -B tools/plan9-analyzer/plan9_analyzer.py prepare \
  --project-root /path/to/go-repo \
  --work-dir /tmp/plan9-work

python3 -B tools/plan9-analyzer/plan9_analyzer.py for-plan \
  --project-root /path/to/go-repo \
  --work-dir /tmp/plan9-work \
  --package-dir internal/foo \
  --tag foo \
  --tags "" --amd64-level 1
```

多区域回查用 `query`；完整 CFG 用 `analyze --save-cpg` 加 `render-cfg`。

### 5. `analyze`：单项目分析或 `cpg.json` 重放

```bash
# 默认独立 L0-L3 模式，保留 cpg.json 供后续 query / render-cfg 使用
python3 -B tools/plan9-analyzer/plan9_analyzer.py analyze \
  --project-root /path/to/go-repo \
  --out-dir /tmp/plan9-out/repo \
  --work-dir /tmp/plan9-work \
  --save-cpg

# 传入外部目标资产启用 L4 匹配
python3 -B tools/plan9-analyzer/plan9_analyzer.py analyze \
  --project-root /path/to/go-repo \
  --out-dir /tmp/plan9-out/repo-l4 \
  --work-dir /tmp/plan9-work \
  --target-assets migration/source-migration/go-kunpeng-migration/assets/plan9-arm64
```

### 6. `batch`：对本地开源项目语料只读批量扫描与缺口聚合

只读扫描 `--corpus-root` 下的各 Go 仓库（兼容平铺单层目录与 `<owner>/<repo>` 双层目录，自动按 `owner__repo` 命名输出子目录避免同名仓库覆盖），或通过 `--project-list` 读取项目清单文件（忽略空行与 `#` 注释，支持绝对路径或相对 `--corpus-root` 的路径，按顺序去重）。可用 `--project` / `--projects` 按 `owner/repo`、`owner__repo` 或唯一目录名筛选（重名时报错）。

输出 `projects.csv`（末尾附 `path` 列记录仓库绝对路径）、`summary.json`（含 `top_direct_gap_opcodes`、`top_propagated_roots`、`top_gap_reasons`、`top_residual_clusters`），加 `--audit` 时额外输出 `audit.json`。

```bash
# 扫描目录（平铺或 <owner>/<repo> 布局）
python3 -B tools/plan9-analyzer/plan9_analyzer.py batch \
  --corpus-root /path/to/go-corpus \
  --out-dir /tmp/plan9-corpus-report \
  --work-dir /tmp/plan9-work \
  --jobs 4 \
  --audit

# 按绝对路径清单跨多个根目录扫描（可省略 --corpus-root）
python3 -B tools/plan9-analyzer/plan9_analyzer.py batch \
  --project-list /path/to/projects.txt \
  --out-dir /tmp/plan9-list-report \
  --work-dir /tmp/plan9-work \
  --jobs 4 \
  --audit
```

### 7. `query`：查询函数与区域的数据流切片证据

```bash
python3 -B tools/plan9-analyzer/plan9_analyzer.py query \
  --cpg /tmp/plan9-out/repo/cpg.json \
  --function pkg.Fn \
  --region body \
  --json
```

### 8. `audit`：查看规则依赖图、节点影响范围与缺口归因

```bash
python3 -B tools/plan9-analyzer/plan9_analyzer.py audit graph
python3 -B tools/plan9-analyzer/plan9_analyzer.py audit impact --node rule:indexed-read-before-write
python3 -B tools/plan9-analyzer/plan9_analyzer.py audit gaps --analysis-dir /tmp/plan9-out/repo
```

### 9. `render-cfg`：渲染控制流 Mermaid Markdown

```bash
python3 -B tools/plan9-analyzer/plan9_analyzer.py render-cfg \
  --input /tmp/plan9-out/repo/cpg.json \
  --output /tmp/plan9-out/repo/cfg.md
```
