# 算子/配方资产 backlog

> 桶 4b 的配方需求与实战暴露的资产级修订登记于此。条目格式：来源 / 现象 / 建议动作 / 状态。

## SKILL-11 s2-encode 预清零表契约的性能代价

- 来源：compress（without-arm→aarch64）迁移实战，4KB 块场景实测
- 现象：候选契约要求"调用方每次传预清零 uint32 表"（镜像 Go 参考的表纪律），每块清零 256KB；官方 amd64/官方 arm64 用脏表池 + 候选校验。迁移版比官方慢 **+54~70%**（官方 asm 比自家 Go 快 27%，迁移 asm 慢 22%）
- 建议动作：arm64 内核增补脏表 + 候选校验契约（需修订 s2-encode 配方资产与差分 harness），不在项目树手改生成骨架
- 状态：待资产修订

## SKILL-12 huff0-decode 单通用循环 vs 官方 tablelog 分档

- 来源：compress（without-arm→aarch64）迁移实战
- 现象：官方 6 个循环（1x/4x × 4b/8b/generic 按 peekBits=64-tableLog 分档），配方产出 2 个通用循环；大输入 **+20~35%**（4X/twain 甚至比自家纯 Go 慢 13.6%），小输入持平
- 建议动作：配方增加按 peekBits 分档的专用变体，或宿主分派前按 tablelog 择路（variants_spec 增分档变体 + selectVariant 按 tablelog 分派）
- 状态：待资产修订
