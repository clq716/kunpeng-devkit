---
status: current
covers: []
verified: ef740ee4
---
# Go 迁移 Skill 文档入口

修改 `migration/source-migration/go-kunpeng-migration/`（下称 Skill）之前先读本页。执行一次迁移时不用读这里，按 Skill 的 `SKILL.md` 做。

## 1. 怎么读

1. 在下表找到要改的部分，只读对应的一篇设计，再读代码。
2. 想换做法之前查[决策记录](决策记录.md)。里面有已经否定的做法和重议条件。
3. 数量、步骤名和子命令看[现状](现状.md)，不要引用别处的旧数字。
4. 找下一步做什么，看[待办](待办.md)。别处写的“后续”“遗留”都以待办为准。

代码与文档不一致时以代码为准，并在同一次提交里改正文档。

| 要改什么 | 先读 | 代码（相对 Skill 目录） |
| :--- | :--- | :--- |
| 六阶段流程、状态、门禁、多路线 | [设计文档](go-kunpeng-migration%20设计文档.md) | `scripts/state_manager.py`、`scripts/go_verify_gate.py` |
| Plan 9 全链路概览 | [流程与资产梳理](analyze/Plan9迁移流程与资产梳理.md) | `scripts/plan9_*.py`、`scripts/c2plan9.py` |
| 单包交付命令 | [阶段 4 流程](analyze/Plan9阶段4流程收敛设计.md) | `scripts/plan9_deliver.py` |
| 库内核的召回与对拍认定 | [通用召回与对拍认定](analyze/Plan9算子通用召回与对拍认定设计.md) | `scripts/plan9_adopt.py` |
| 签名视图、聚合类型、循环段 | [签名展开与循环段](analyze/Plan9签名展开与循环段匹配设计.md) | `scripts/plan9_views.py` |
| 带常量参数的算子 | [算子参数化](analyze/Plan9算子参数化设计.md) | `scripts/asset_registry.py` |
| 短输入、内核性能、上下文包 | [耗时与性能分析](plans/Plan9迁移耗时与性能分析及优化思路-20261224.md) | `scripts/go_oracle.py`、`assets/plan9-arm64/` |
| AMD64 静态分析 | [静态分析工具设计](analyze/AMD64静态分析工具设计.md)，专题见第 2 节 | `scripts/plan9-analysis/`、`assets/plan9-analysis/` |
| Skill 的 Plan 9 参考文档 | [处置表](plans/plan9-docs-restructure-20261224/处置表.md)、[说法冲突核实](plans/plan9-docs-restructure-20261224/说法冲突核实.md) | `source-migration-scan/references/plan9/` |
| 算子入库与溯源 | [收割工具](../../../tools/go-kunpeng-asset-harvester/SKILL.md) | `tools/go-kunpeng-asset-harvester/` |

## 2. 静态分析专题

| 文档 | 何时读 |
| :--- | :--- |
| [plan9-analyzer 使用与语义说明](analyze/plan9-analyzer使用与语义说明.md) | 查命令、输出字段和诊断含义 |
| [语义关系与资产](analyze/AMD64语义关系与资产.md) | 新增或修改 L3 关系规则 |
| [静态分析资产维护](analyze/AMD64静态分析资产维护.md) | 判断缺口该改哪一层 |
| [指令副作用与点积](analyze/AMD64指令副作用与点积.md) | 新增指令形态、标志位或饱和语义 |
| [宽乘法与归约判定](analyze/AMD64宽乘法与归约判定.md) | 进位链、整数归约 |
| [调用与访问边界](analyze/AMD64调用与访问边界.md) | 调用依赖、长度和别名证明 |
| [宏来源字段](analyze/AMD64宏来源字段.md) | 宏展开和行号对不上 |
| [函数行为视图](analyze/AMD64函数行为视图.md) | 改 `lifted.txt` 的内容 |
| [成对样本](analyze/AMD64与ARM64成对样本.md) | 用同包双架构实现核对规则 |
| [资产缺口与分层验收](analyze/AMD64资产缺口与分层验收.md)、[工具测试](analyze/AMD64静态分析工具测试.md) | 设计用例和验收口径 |

## 3. 使用、报告与台账

| 文档 | 内容 |
| :--- | :--- |
| [使用文档](go-kunpeng-migration%20使用文档.md) | 面向使用者：环境、触发方式、产物和异常处理 |
| [全量迁移实测](reports/Go源码迁移Skill全量迁移实测报告-20261224.md) | 11 个项目，被测版本 `9f43e29`，早于单包命令和试跑认定 |
| [Plan 9 迁移实测记录](reports/Plan9迁移实测记录-20261224.md) | xxhash、fzf、parquet-go 的实验数据，版本 `8e80e21c` |
| [三通道基线](reports/Go源码迁移Skill三通道基线度量报告.md) | 145 个项目的通道分布，早于试跑认定 |
| [资产沉淀报告](资产沉淀报告.md) | 由收割工具从 `asset-provenance-ledger.json` 生成，不要手改 |

`archive/` 是已完成或被取代的文档，[归档索引](archive/README.md)写明每一篇的状态。除非追查历史，不要读。

## 4. 维护规则

- 每篇有效文档开头写 `status`、`covers`、`verified`。`covers` 列出它描述的代码，`verified` 是最后一次对照代码的提交。
- 改了 `covers` 里的代码，就复核文档并更新 `verified`。
- 一个事实只写一处。数量和子命令由脚本写进《现状》，不手写进设计文档。
- 方案做完后，在同一次提交里更新设计文档、决策记录和待办，再移走方案。
- 实测报告写明日期和被测提交，之后不改数据。
- 文档按内容归类，不按工具名建目录。仓库是公开的，文档里不写机器地址、账号和密钥名。

检查脚本是[doc_check.py](tools/doc_check.py)。提交前在仓库根目录运行：

```bash
python3 -B doc/source-migration/go-kunpeng-migration/tools/doc_check.py status --write
python3 -B doc/source-migration/go-kunpeng-migration/tools/doc_check.py check
```

`check` 有错误时返回 1，包括失效链接、入口找不到的文档、缺少文档头、《现状》过期。“待复核”列出代码已改、文档还没有重新核对的篇目，加 `--strict` 时也返回 1。文档头的写法照抄任意一篇设计文档，实测报告改用 `status: report` 和 `tested: <被测提交>`。
