# Go Plan 9 汇编迁移的五个鲲鹏 920 实测案例

> 已归档，仅供追查历史。状态和替代文档见[归档索引](../README.md)。

2026-12-21 整理。只使用已保存的 Linux ARM64 实测，未重新运行测试。选取五个不同项目，分别展示已有汇编调优、双包交付、保留上游实现、数值计算和资产自动生成。它们是成功案例选集，不能据此估算 183 个项目的平均收益。

## 哪些工作变快了

| 项目及冻结提交 | 实测对象 | 同机对照 | 耗时降低 | 加速比 | 验收范围 |
|---|---|---|---:|---:|---|
| golang/snappy · `9ae09f52` | `emitLiteral` 混合负载 | 上游原版 ARM64 | **14.1%** | 1.16× | Go 项目六阶段 |
| google/font-go · `3ece4707` | 定点、浮点两个包 | 各包 `noasm` | **32.2%、37.6%** | 1.47×、1.60× | 两包及仓库六阶段 |
| goccy/go-json · `476d0bbc` | 字符串转义，60 组 | 原 ARM64 扫描器加 Go 转义 | **36.3%** | 1.57× | 编码包 |
| milvus-io/milvus · `1b05dd5d` | 内积 IP、平方 L2，各 14 个长度 | 同算法的原 Go 计算逻辑 | **47.1%、41.4%** | 1.89×、1.71× | 两个计算入口及上层调用 |
| parquet-go/parquet-go · `047e1ba3` | `Sum64`，25 个长度 | 原包 ARM64 默认 Go 实现 | **9.7%** | 1.11× | 单入口生成及实机验证 |

以候选耗时除以对照耗时得到比值 r，耗时降低为 (1 − r) × 100%，加速比为 1 / r。多组负载对各组耗时比取等权几何均值，包含变慢的测点。数值只适用于表中列出的负载，不能推算整款应用的吞吐或延迟。

## 1. Snappy 在已有 ARM64 汇编上继续提速

同一轮混合负载中，原版 ARM64 的中位耗时为 101.755 ns，修正写入宽度后为 118.150 ns，最终候选为 87.445 ns。与同轮纯 Go 的 92.435 ns 相比，候选耗时也低 **5.4%**。[四路原始计时][sn-raw]

短块先读完再写。65 至 512 字节且不重叠时分块复制，长块和中段重叠继续使用原复制路径。覆盖错位、重叠和页边界。全尺寸向量化曾使大块慢 14% 至 30%，未采用。

[最终六阶段记录][sn-final]中，默认与 `noasm` 各通过 38 项、跳过 2 项。另一次三轮复测的同一入口相对 Go 耗时低 4.4%。[五入口记录][sn-five]包含上游原有加速，不能全部归功于本次改动。

## 2. font-go 在保持舍入规则的同时交付两个包

定点与浮点各测两种负载、每种三对。按 [同一轮目录复验][font-run] 的配对中位数计算，两个包相对 Go 的耗时比分别为 0.6782、0.6240。浮点的两种负载分别降低 45.8% 和 28.2%，收益随负载变化。

[交付记录][font]显示定点 31 组、浮点 286 组对照 AMD64 SIMD 结果。浮点 Go 路径存在舍入差异，仅用于计时。将严格浮点选项写入计划后，两个同名汇编产物可分别从归档重建，9 项仓库检查通过。定点原始静态图仍有未解析部分。

## 3. go-json 保留更快的上游扫描器

保留原 ARM64 扫描器，新增两条 NEON 转义入口，按剩余容量选择写入方式。[第九轮 60 组实测][json-data]中 58 组更快，按每组四对计时的耗时比中位数汇总为 0.6365。这一结果包含缓冲区处理优化。

[包级记录][json-proof]覆盖 38,609 个 AMD64 前缀结果和 158,400 个整串对照。紧容量的 64 字节周期性引号样本从 116.1 ns 增至 133.7 ns，慢 15.2%。整仓 vet 在原版和候选上均有相同的 22 项告警。

## 4. Milvus 中长向量受益，短向量仍有调用成本

[三轮交替计时][milvus-data]覆盖长度 0 至 65,537。按每个长度的配对耗时比中位数计算，长度至少 32 的九个测点中，IP 和 L2 分别加速 **5.02× 和 4.16×**。长度为 1 时，两者耗时分别为 Go 的 4.63 倍和 4.87 倍。总表包含全部 14 个测点。

[正确性与调用记录][milvus-proof]显示，早期有 1,589 个 NaN 位差。恢复源端累加分组、融合乘加和 NaN 处理后，17,456 个输出与 AMD64 逐位一致。另核对 17,328 个上层输出。计时仅覆盖计算入口，未测数据库查询吞吐。

## 5. parquet-go 从静态匹配直接生成 ARM64

阶段 4 识别只读常量表、四路累加和尾部处理，匹配 [整函数资产][sum-plan]，由 [生成记录][sum-build] 追溯至 ARM64 产物。单入口样本在 AMD64 两种、ARM64 四种构建下各对照 10,079 条结果，输出逐字节一致。[源端结果][sum-amd]与[目标端结果][sum-arm]

每个长度两版各测六次，按[候选][sum-new]与[原版][sum-old]的中位耗时之比汇总。25 个长度中 23 个更快。64 KiB 从 9,470 ns 降至 7,259 ns，耗时低 **23.3%**。4 字节和 7 字节分别慢 9.2% 和 3.0%。[原包分析][sum-full]另有五个批量入口未解决。

## 如何使用这些证据

演示完整交付可选 font-go，说明已有 ARM64 仍可调优可选 Snappy，展示阶段 4 自动生成可选 parquet-go。各例来自不同迭代版本，包含人工审查与方案选择。链接指向本机保留的测试报告，单独检出 Git 仓库可能不含这些报告。

[sn-raw]: ../../../../migration/source-migration-test/go-kunpeng-migration-selftest/reports/codex-overnight-20261217/P0079/literal/results2/samples.json
[sn-final]: ../../../../migration/source-migration-test/go-kunpeng-migration-selftest/reports/codex-overnight-20261217/P0079/交接.md
[sn-five]: ../../../../migration/source-migration-test/go-kunpeng-migration-selftest/reports/codex-overnight-20261217/P0079/literal/final/medians.json
[font-run]: ../../../../migration/source-migration-test/go-kunpeng-migration-selftest/reports/codex-overnight-20261217/P0177/proof/verified-directory.log
[font]: ../../../../migration/source-migration-test/go-kunpeng-migration-selftest/reports/codex-overnight-20261217/P0177/交接.md
[json-data]: ../../../../migration/source-migration-test/go-kunpeng-migration-selftest/reports/codex-overnight-20261217/P0071/result9/ratios.json
[json-proof]: ../../../../migration/source-migration-test/go-kunpeng-migration-selftest/reports/codex-overnight-20261217/P0071/交接.md
[milvus-data]: ../../../../migration/source-migration-test/go-kunpeng-migration-selftest/reports/codex-overnight-20261217/P0105/arm3/abba.csv
[milvus-proof]: ../../../../migration/source-migration-test/go-kunpeng-migration-selftest/reports/codex-overnight-20261217/P0105/上层验证.md
[sum-plan]: ../../../../migration/source-migration-test/go-kunpeng-migration-selftest/reports/codex-overnight-20261217/S4SumBytes/logs/gen2/suggest.json
[sum-build]: ../../../../migration/source-migration-test/go-kunpeng-migration-selftest/reports/codex-overnight-20261217/S4SumBytes/micro/gen2/reports/plan9/trial_arm64.build.json
[sum-amd]: ../../../../migration/source-migration-test/go-kunpeng-migration-selftest/reports/codex-overnight-20261217/S4SumStudy/run1/parity.sha256
[sum-arm]: ../../../../migration/source-migration-test/go-kunpeng-migration-selftest/reports/codex-overnight-20261217/S4Replays/zs4sum64pilot1/logs/compare/parity.sha256
[sum-new]: ../../../../migration/source-migration-test/go-kunpeng-migration-selftest/reports/codex-overnight-20261217/S4Replays/zs4sum64pilot1/logs/compare/candidate.bench
[sum-old]: ../../../../migration/source-migration-test/go-kunpeng-migration-selftest/reports/codex-overnight-20261217/S4Replays/zs4sum64pilot1/logs/compare/original.bench
[sum-full]: ../../../../migration/source-migration-test/go-kunpeng-migration-selftest/reports/codex-overnight-20261217/S4SumBytes/logs/p0126-plan.json
