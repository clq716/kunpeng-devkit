# ARM 迁移总结报告

> 项目：<SOURCE_ROOT>
> 原始源码校验：<与本轮起始基线一致>
> 构建系统：<go mod / Bazel / Make / Blade>
> 迁移日期：<开始日期 ~ 结束日期>
> 最终状态：编译成功

---

## 一、重要提示与建议

<第4节 重要提示与建议>

---

## 二、各阶段执行时长

<第1节 各阶段执行时长表格>

---

## 三、修改文件清单

<第2节 修改文件清单>

### 修改统计
- 修改文件总数：<N>
- 源码文件（.go）：<N>
- Go 汇编文件（.s）：<N>
- 构建配置文件（go.mod / BUILD / Makefile 等）：<N>
- 其他：<N>

### 未包含在 patch 中的二进制文件改动

> 以下二进制文件改动未纳入 `migration.patch`，需单独处理。完整列表见 `$WORK_DIR/reports/binary_files.txt`。

| 文件路径 | 改动类型 | 处理建议 |
|---------|---------|---------|
| <路径> | 新增/修改/删除 | 重新编译 / 从 Kunpeng 环境获取 / 随依赖包分发 |

---

## 四、迁移过程摘要

| 阶段 | 关键结果 |
|------|---------|
| 1 环境检测 | <识别的构建系统、Go 版本、CGO 状态、安装/升级的工具及版本> |
| 2 依赖分析 | <Go 模块依赖数、CGO 依赖数、Go 汇编文件数、命中免检清单数、待确认数> |
| 3 用户确认 | <确认项数、切换依赖数> |
| 4 源码迁移扫描 | <扫描问题数、已修复数、按类型分布> |
| 5 编译验证 | <编译尝试次数、修复错误数、最终结果、编译方式（交叉/原生）> |

---

### 普通 Plan 9 算子改造与选型

<简述本轮采用的规则、相应负载的实测耗时改善及待验证事项，并给出算子匹配情况摘要。已生成独立文档时链接 [Plan 9 算子优化报告](plan9_operator_optimization_report.md)——该文档含「算子库匹配情况」章节（未匹配 / 已匹配 / 优化库优化一次性通过与返工后通过 / 手动优化 / 撤回）。>

<算子匹配情况：汇编函数已匹配 <N>/<M>；优化库优化 <N>（一次性通过 <N>、返工后通过 <N>）、手动优化 <N>、未匹配 <N>（回炉/保持标量）、撤回 <N>。>

每个可行的 SVE 候选均对应生成、接入和测试证据。缺项标记为待验证，并附具体原因。

| 真实入口及源区域 | 算子 / 融合范围 | 候选、ISA、发码及分派 | 功能结果 | 入口基线与实测摘要 | 选型状态、原因及证据 |
|---|---|---|---|---|---|
| <包、函数、源指令> | <规则 ID 或兼容迁移> | <candidate_id、实际目标符号、native / WORD / mixed> | <测试及结果> | <关键负载的改善率，或待验证 / 无需性能测试> | <不适用 / 待验证 / 已测未采用 / 已采用 / 撤回及日志> |

## 五、相关文件路径

| 文件 | 路径 |
|------|------|
| 环境检测报告 | $WORK_DIR/reports/environment_check_report.md |
| 依赖分析报告 | $WORK_DIR/reports/dependency_analysis_<项目名>.md |
| 修复历史 | $WORK_DIR/reports/fix_history.txt |
| DevKit 扫描报告 | $WORK_DIR/reports/devkit-<时间戳>/ |
| 单一真相源状态账本 | $WORK_DIR/reports/migration_state.json |
| 时间线日志 | $WORK_DIR/reports/timeline.log |
| 编译日志 | $WORK_DIR/logs/build_<N>.log |
| 迁移 patch | $WORK_DIR/reports/migration.patch（源码+构建配置，排除二进制） |
| 二进制改动清单 | $WORK_DIR/reports/binary_files.txt |
| ARM 适配确认清单 | $WORK_DIR/kunpeng_confirmed.md |
| Plan 9 算子优化报告（含算子库匹配情况） | $WORK_DIR/reports/plan9_operator_optimization_report.md |

---

## 六、编译产物与编译命令

> 取编译成功那次为准。

| 项目 | 内容 |
|------|------|
| 编译方式 | <交叉编译（x86→arm64）/ ARM 原生编译> |
| 编译产物目录 | <产物目录路径> |
| 编译产物架构 | <ELF 64-bit LSB executable, ARM aarch64> |
| 编译命令 | <完整编译命令；优先从上下文获取，上下文无则从编译日志提取> |
