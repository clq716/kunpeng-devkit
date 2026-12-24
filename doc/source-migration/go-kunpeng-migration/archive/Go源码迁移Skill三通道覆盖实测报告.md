# Go 源码迁移 Skill 三通道覆盖实测报告

> 已归档，仅供追查历史。状态和替代文档见[归档索引](README.md)。

## 1. 元信息与口径

- 基线关系（2026-12-23 补注）：本报告是阶段二的首次度量，保留为历史记录。它按函数行与 `fast_path`、`located`、`upstream_c_source` 判定，通道 B 的实现口径为 0，另算的兼容孪生 423 处只是设计上限，没有经过准入。三通道占比以[三通道基线度量报告](../reports/Go源码迁移Skill三通道基线度量报告.md)为唯一权威基线：按 `c_seed_route` 重算并去重，跨构建孪生经一致性准入后自收口修补 WP3 起计入通道 B。按该口径，可实施目标 1111 个里通道 B 为 291 个（26.2%），其中跨构建孪生 224 个、同族参考 67 个。第 4 节的三个机制问题里，基线标签与运行时分派两项由跨构建孪生准入绕开；上游 C 为 0 的原因是冻结语料的快照不含 `.c` 文件，检测链路本身没有缺陷。
- 实测日期：2026-12-22。引擎指纹 `engine_sha256=38eb4ce752f4`，对应分支 `go-mig-v8` 提交 `416ef91f`（阶段一 P0）与 `ca67b9da`（文档）。
- 数据来源：当前引擎对 v1 固定语料 183 项目的完整复跑，结果目录 `plan9-analysis-results/run-fov2li73`（dev 111 项）与 `run-63sri8_8`（validation 72 项）。逐函数证据读取自 `matching/p*/migration-briefs.json`。
- 复跑命令：`python3 -B migration/source-migration-test/go-kunpeng-migration-selftest/run_analysis_corpus.py --split dev|validation --work-dir "$HOME/Workspace/plan9-analysis-results"`。
- 通道判定条件与[目标流程设计](../Go源码迁移Skill目标流程设计文档.md)一致：通道 A 为 `fast_path=true`；通道 B 为 `fallback_status.verdict=="located"` 或 `upstream_c_source` 非空；通道 C 为两者皆无的有效函数。本报告另核算设计意图上限口径：同包存在签名兼容的跨构建纯 Go 孪生（`other_build_implementations.signature_verdict=="compatible"`）也计入通道 B。
- 12-16 冻结基线由旧引擎产出，其基线口径为调用点线索（continuation、alternate-branch 即算），与现行口径不可直接比较，仅作对照。

## 2. 项目漏斗

| 阶段 | 项目数 | 说明 |
| --- | --- | --- |
| 语料总计 | 183 | v1 冻结清单 |
| error | 20 | 前端失败，其中至少 compress、circl、gmsm 为下文第 6 节的审计不一致，匹配数据仍完整 |
| no_active | 14 | 有 amd64 汇编但默认构建下无激活函数 |
| no_asm | 18 | 无 amd64 汇编，无需迁移 |
| 产出匹配数据 | 145 | 共 3202 条函数行 |

## 3. 三通道覆盖总账

函数行 3202 条中 `in-scope` 1653 条；去重后有效迁移目标 1436 个，通道分布如下。

| 通道 | 函数数 | 占比 | 判定字段 |
| --- | --- | --- | --- |
| A 高频标准核直出 | 149 | 10.4% | `fast_path=true` |
| B 纯 Go 基线或上游 C（实现口径） | 0 | 0.0% | `located` 基线与上游 C 均为 0 |
| B 设计意图上限（含兼容孪生） | 423 | 29.5% | 兼容孪生 423，全部来自跨构建标签分支 |
| C 纯汇编孤岛 | 864 | 60.2% | 上述证据皆无 |
| 非迁移目标 | 1766 | 行级 55% | 见第 5 节 |

项目级：A 或 B 至少覆盖一个函数的项目 66/145（46%）；仅能靠通道 C 的项目 39 个（spago、gonum、simdjson-go、monetr、kyber 等）；仅通道 A 的项目 6 个。含自然循环的 766 个目标函数中 A 与 B 上限合计覆盖 219（29%）。

通道 A 的 149 个全部来自 dev 集。validation 按冻结纪律资产绑定基线为 0，新增绑定按绝对数量核对，因此验证集的通道 A 覆盖率恒为 0，属语料设计而非引擎能力。

## 4. 通道 B 实际覆盖率（重点结论）

当前引擎实现口径覆盖率为 0%：1436 个有效函数无一取得 `located` 基线，`upstream_c_source` 全仓 0 行。设计意图上限 29.5%（423 个），差距不是语料没有孪生，而是三个机制问题：

1. 基线构建只追加单一 `noasmtest` 标签（[hosts.go](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/hosts.go) 的 `baselineContext`）。这是 klauspost 系私有约定，语料孪生实际挂载的约定一个都激活不了。gmsm `internal/bigmod/nat_noasm.go`（`purego` 标签）为典型：引擎已枚举出孪生文件与签名，基线资格仍判 `no-baseline-implementation`。
2. 运行时分派孪生整体失格。`blake2b_generic` 这类无标签同包实现在基线构建下与汇编共存，触发 `entry-active-in-baseline` 拒判；现行提取器不再产出旧引擎的入口基线参考，entry-baseline 角色引用数为 0。
3. 上游 C 嗅探在匹配阶段失效。12-16 全量 run 中 weaviate 有 18 条高置信 `x86-intrinsic-c` 证据，复跑全仓 `upstream_c_source` 为 0 行，匹配管线未向 `file_sources` 注入 `project_root`。

孪生证据规模：610 个函数行存在跨构建孪生，签名兼容 742 处、不兼容 18 处。条件分布（实例数）：`GOARCH=arm64` 254、`GOARCH=wasm` 146、`math_big_pure_go` 60、`purego` 52、`goexperiment` 48、`!amd64` 42、`generic` 40、`GOARCH=arm` 24。其中 254 处 `GOARCH=arm64` 孪生是现成 arm64 纯 Go 实现，可直接充当参照实现，价值高于普通语义参考。

真实通道 B 覆盖率介于 0% 与 29.5% 之间：12-16 冻结基线的 21.8%（486/2228，含 19 条上游 C）是宽松线索口径，偏理想；现行 0% 是过严资格判定，偏悲观。

## 5. 通道 C 构成与非目标构成

通道 C 864 个函数的路由分布与规模：

| 维度 | 分布 |
| --- | --- |
| 实施路由 | `c2plan9-isa-synthesize` 623、`c2plan9-primitive` 136、`short-scalar-plan9` 79、`c2plan9-skeleton` 26 |
| 指令规模 | ≤200 ops 597（69%）、201 至 499 ops 90、≥500 ops 177（20%） |

非迁移目标 1766 行的构成：`out-of-scope` 1432（无 Go 声明 412、导出无仓内调用方 387、含 CALL 264、Go 帧不完整 150、无仓内调用方 118、x86 系统原语 84、仅函数值 17）、`hw-probe` 117、评审路由 193（控制流 159、符号地址 34）、冗余 x86 档位 24。其中导出无调用方与无仓内调用方合计 505 行，是 `repo-callstack` 准入收缩挤出的潜在目标，对应[演进步骤](Go源码迁移Skill演进优化步骤文档.md) 2.3 的受控降级范围；计入与否会使通道 C 分母波动约 15%。

## 6. 附带发现的回归

1. briefs 与索引一致性审计失败：现行引擎把 `out-of-scope` 与 `hw-probe` 函数从索引 `functions` 排除，但 `plan9_match` 产出的 briefs 文档仍保留这些行，触发 analysis_scores.py 第 151 行的集合一致性校验失败，compress、circl、gmsm 等项目被 harness 判为 error。修复前语料回归无法回绿。
2. 上游 C 嗅探失效，见第 4 节原因 3。

## 7. 步骤 2.0 校准结论与优先级

1. 先修两个回归（审计一致性、上游 C 注入），两者都是小改动且阻塞语料回归。
2. 基线构建标签按孪生文件自身条件自适应激活：引擎已枚举每个孪生的激活条件，按条件构造基线构建即可把通道 B 从 0% 拉向上限 29.5%，是当前投入产出比最高的一项。
3. 为运行时分派孪生恢复同构建同签名唯一实现的基线资格，必须带签名核对防误判。
4. 通道 C 占 60.2% 且 69% 不超过 200 ops，切片还原成本可控；`lifted.txt` 可读性与 qemu 黄金向量流应与通道 B 修复并行推进，不能只押通道 B。

## 8. 未验证范围

- 本报告只统计静态证据存在性。孪生实现的语义一致性未验证，`oracle_consistency` 定级（`bit-exact`、`float-ulp`、`round-trip`、`semantic-mismatch`）属步骤 2.1，尚未建设，因此 423 个上限函数的实际可用比例待定级后才能确定。
- 通道 A 覆盖只反映 dev 集；validation 的通道 A 数据受冻结纪律限制，无法用于能力评估。
- error 项目 20 个的前端失败未逐个归因；仅核对了审计不一致的 3 个项目。
- 聚合统计为一次性只读脚本（临时目录），未沉淀为正式自测入口；复算需按第 1 节命令复跑后对 `migration-briefs.json` 重新聚合。
