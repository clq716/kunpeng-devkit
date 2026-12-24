# Go 源码迁移 Skill 多路线协同与隔离优化执行文档集

> 已归档，仅供追查历史。状态和替代文档见[归档索引](../../README.md)。

本目录将 [多路线协同与隔离现状问题分析-20261223.md](../多路线协同与隔离现状问题分析-20261223.md) 梳理出的问题与收敛方案，按改动领域拆分为 4 份可独立派发给编码 Agent 的逐步骤执行方案，并明确它们与正在推进中的 [阶段4构建时机与Go镜像缓存逐步骤执行方案-20261223.md](../阶段4构建时机与Go镜像缓存逐步骤执行方案-20261223.md) 之间的协同顺序和文件边界。

核查基线为 `go-mig-v8` 分支提交 `2d596d95`（2026-12-23，已完成 `plan9-analyzer` 内置回迁及构建时机方案 Step 1–2）。以下所有脚本、资产与参考文档路径均相对 `migration/source-migration/go-kunpeng-migration/`。

## 一、四类优化文档总览

| 分类 | 执行文档 | 解决的现状问题 | 核心目标 | 预计主要修改文件 |
| :--- | :--- | :--- | :--- | :--- |
| 01 预检与隔离 | [01-预检文件划界与分析器隔离执行方案.md](01-预检文件划界与分析器隔离执行方案.md) | P2、P3、P5、AVO fork 误判 | 预检前置文件所有权划界，修复根目录 `Makefile` 识别与 `skill-builtin` 目标丢失，隔离 `plan9-analysis` 不触碰 Sonic Native `.s`，改为按需加载分析器并补齐 `missing_go_cpg` 条件 | `scripts/preflight_scan.py`、`scripts/plan9-analysis/plan9_analyzer.py`、`scripts/plan9-analysis/plan9-cfg/analyze.py`、`source-migration-scan/SKILL.md` |
| 02 台账与门禁 | [02-多工作流台账分片与门禁隔离执行方案.md](02-多工作流台账分片与门禁隔离执行方案.md) | P1、P4、P6、跨流程 DAG 断点、JIT 与 `baseline ready` 衔接 | 扩展 `delegations` 与 `sonic_native_targets` 台账，放行已登记委托落盘的 `.c`，按工作流拆分 `evaluate_gate`，补齐 `baseline --phase ready` 对 Sonic Native JIT 的预期缺口判定、原语头纯 C99/ACLE 校验与 4 组跨路线金丝雀自测 | `scripts/state_manager.py`、`scripts/plan9_verify_entries.py`、`scripts/go_verify_gate.py`、`scripts/asset_registry.py`、`SKILL.md`、`source-migration-scan/SKILL.md`、`cpp-delegation.md`、`native-loader-migration.md`、`native-loader-build.md` |
| 03 Sonic Loader | [03-SonicLoader默认非官方配套与子模块切换执行方案.md](03-SonicLoader默认非官方配套与子模块切换执行方案.md) | 第五章 5.1 全部 4 处缺口、子模块 `switch` 盲区 | 集中登记锁定版本的非官方 Sonic Loader 配置，`asm2arm_build.py setup` 同步检出 `loader/` 并登记，预检自动提示官方 `sonic/loader` 替换，`switch` 支持子模块 `go.mod`/`go.sum` 并提示本机绝对路径 `replace` 风险 | `environment-prepare/assets/tool-sources.json`、`scripts/tool_registry.py`、`scripts/asm2arm_build.py`、`scripts/preflight_scan.py`、`scripts/state_manager.py`、`dependency-analysis/SKILL.md`、`native-loader-prepare.md`、`tool-registry.md`、`kunpeng-confirmed-write.md` |
| 04 外部依赖探测 | [04-第三方amd64专属Go依赖探测与分层免检清单执行方案.md](04-第三方amd64专属Go依赖探测与分层免检清单执行方案.md) | 第六章 `base64x` 类外部依赖盲查与免检清单空白 | 新增纯标准库只读模块 `scripts/go_dep_probe.py` 扫描实际 import 的第三方包并输出四档结论，接入预检报告与待确认项，建立任务级、机器级与内置基线三层免检清单并改精确模块名匹配 | `scripts/go_dep_probe.py`（新增）、`scripts/tool_registry.py`、`scripts/preflight_scan.py`、`dependency-analysis/assets/kunpeng_confirmed_template.md`、`dependency-analysis/SKILL.md`、`kunpeng-confirmed-write.md`、`environment-prepare/references/tool-registry.md` |

## 二、执行前已固定的 4 项设计约定

为保证接手 Agent 可以直接按文档执行而无需中途反问，本套文档对现状分析中列出的待拍板边界统一采用以下默认约定（如后续需要调整，只需修改对应条款后再派发）：

1. 共享原语头 `assets/plan9-arm64/atoms/primitives/` 继续由 Plan 9 与 Sonic Native 共用，并在 `asset_registry.py validate --strict` 中冻结纯 freestanding C99/ACLE 兼容性校验，禁止引入仅 `c2plan9.py` 可解析的私有宏或非标准扩展。
2. 对 `arm64-pure-go-fallback` 类型的第三方依赖（amd64 有汇编加速、arm64 退化为纯 Go 实现，例如新版 `base64x`），阶段 2 在 `preflight.json` 与依赖分析报告中单独列为性能优化提示，不作为阶段 3 阻塞待确认项；仅 `arm64-blocked`（编译阻断）生成阶段 3 待确认项。
3. 遵循「严禁读取 Sonic Native amd64 汇编」红线，对 Sonic Native 作用域不再在 `dep_generator_route` 中向用户推荐会丢失目标的 `skill-builtin` 选项。`avo` 项目提供 `avo` 与 `skill-builtin` 二选一；Sonic Native 项目提供 `sonic-native` 与 `skip_sonic_native` 显式跳过（混合仓中与 Sonic Native 无关的手写 `.s` 仍按 Plan 9 流程独立推进）。
4. 不把非官方 AVO 实现作为默认方案。官方 `github.com/mmcloughlin/avo` 项目默认走 Skill 内置 Plan 9 路线；仅在项目已自带且具备真实 ARM64 生成证据的 `avo` fork（或用户显式指定）时走 `avo` 路线。

## 三、与「构建时机方案」及 4 个分类之间的协同排程

当前工作区已提交构建时机方案的 Step 1（`7920ea56`）和 Step 2（`2d596d95`），其剩余 Step 3–8 仍会修改 `preflight_scan.py`、`go_verify_gate.py`、`state_manager.py`、`SKILL.md`、`source-migration-scan/SKILL.md`、`tool-registry.md` 与 `kunpeng-confirmed-write.md`。为防止多 Agent 同时改同一文件造成合并冲突，按以下波次派发与合入：

```mermaid
flowchart LR
    B["前置在途: 构建时机与镜像缓存 Step 3–8"] --> W1A["波次 1A: 分类 01（预检划界与分析器隔离）"]
    B --> W1B["波次 1B（可与 01 并行）: 分类 04 Step 1（独立模块 go_dep_probe.py）"]
    W1A --> W2A["波次 2A: 分类 02（台账分片、C++委托交接与门禁隔离）"]
    W1A --> W2B["波次 2B（可与 02 并行）: 分类 03 Step 1–2（tool-sources + tool_registry + asm2arm_build）"]
    W2A --> W3A["波次 3A: 分类 03 Step 3–5（preflight + state_manager switch 接入与收口）"]
    W1B --> W3B["波次 3B: 分类 04 Step 2–4（preflight + 免检三层加载接入与收口）"]
    W3A --> W4["波次 4: 合并后统一跑跨路线金丝雀与 test_skill_eval_suite.py 回归"]
    W3B --> W4
```

### 文件写集冲突矩阵

| 文件 | 构建时机 Step 3–8 | 分类 01 | 分类 02 | 分类 03 | 分类 04 | 合并顺序要求 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `scripts/preflight_scan.py` | 改 | 改 | - | 改 | 改 | 严格串行：构建时机 → 01 → 03 → 04 |
| `scripts/state_manager.py` | 改 | - | 改 | 改 | - | 严格串行：构建时机 → 02 → 03 |
| `scripts/go_verify_gate.py` | 改 | - | 改 | - | - | 严格串行：构建时机 Step 4 → 02 Step 4 |
| `scripts/tool_registry.py` | 已完（Step 1） | - | - | 改 | 改 | 串行：03 → 04（各加 1 个键，冲突极小） |
| `scripts/asm2arm_build.py` | - | - | - | 改 | - | 仅 03 修改，无冲突 |
| `scripts/go_dep_probe.py` | - | - | - | - | 新增 | 仅 04 新增，可随时并行开发 |
| `scripts/asset_registry.py` | - | - | 改 | - | - | 仅 02 修改，无冲突 |
| `scripts/plan9_verify_entries.py` | 改 | - | 改 | - | - | 串行：构建时机 Step 5 → 02 Step 4 |
| `scripts/plan9-analysis/**` | 禁改 | 仅加可选排除参数 | 禁改 | 禁改 | 禁改 | 仅 01 在 CLI/入口层加只读过滤，严禁改 L0–L3 语义 |
| `SKILL.md` 与 `source-migration-scan/SKILL.md` | 改 | 改 | 改 | - | - | 串行：构建时机 Step 6 → 01 → 02 |
| `environment-prepare/references/tool-registry.md` | 改 | - | - | 改 | 改 | 串行：构建时机 Step 6 → 03 → 04（注意 6144 B 上限） |
| `dependency-analysis/references/kunpeng-confirmed-write.md` | 改 | - | - | 改 | 改 | 串行：构建时机 Step 6 → 03 → 04（注意 100 行上限） |

## 四、所有执行 Agent 必须遵守的公共红线

1. 启动前核对工作区：先运行 `git rev-parse --short HEAD` 与 `git status --short`，确认前置波次提交已合入当前分支；保留工作区中既有未提交文档，严禁执行 `git reset --hard`、`git clean` 或主动 `git push`。
2. 零字节码与零缓存残留：全部 Python 命令使用 `python3 -B`，任务结束前运行 `find migration/source-migration/go-kunpeng-migration -name "__pycache__" -o -name "*.pyc"` 确认输出为空。
3. 不改动 L0–L3 核心分析语义：除分类 01 允许在分析器文件发现入口增加可选 `--exclude-file` / `--exclude-preflight` 路径过滤参数外，严禁改动 `scripts/plan9-analysis/` 与 `assets/plan9-analysis/` 中的任何指令语义、数据流、模式匹配、区域识别或输出格式；变更后必须跑通 `migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_analysis_*.py` 中受影响的分析器自测。
4. 严格遵守 `test_skill_eval_suite.py` 文档规则：
   - 除 `SKILL.md`（`<= 500` 行）和 `*-cases.md` 外，Skill 内全部 `.md` 参考文档必须满足 `<= 100` 行且 `<= 6144` 字节（UTF-8）；
   - `source-migration-scan/references/plan9/` 与 `assets/plan9-arm64/optimizations/playbooks/` 下的文档严禁出现 `asm2arm_build`、`asm2arm_tool`、`定制 LLVM19` 或 `--go-frame`；
   - 全 Skill 文档严禁出现过时工具名、AI 黑话、正文破折号、死链、孤儿文档与不存在的脚本路径；Python 模块 docstring 严禁出现 `\bv[5-9]` 或 `\bz0?[1-9]`。
5. 外置自测与零外网依赖：新增测试一律放入 `migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/`，全部使用本地临时目录与桩脚本，严禁访问外网或依赖宿主机已安装的第三方仓库。
6. 禁止通用代码中硬编码具体开源项目名、私有字段名或单次实验数值（如某特定第三方仓库的业务方法名或实测 ns/op 数值）；仅允许按协议约定的工具源配置（集中放在 `environment-prepare/assets/tool-sources.json` 或受控免检清单）登记工具或依赖模块名。
7. 定向回归必须显式指向 `testcases/...` 子路径，不要对 `go-kunpeng-migration-selftest/` 整目录执行无参数 pytest，避免收集历史 `reports/` 副本引发模块名冲突。
8. 交付汇报必须列明：改动文件清单、复用与移除的逻辑说明、涉及文档的行数与 UTF-8 字节数、定向回归命令与结果计数、以及未在鲲鹏真机验证的范围。
