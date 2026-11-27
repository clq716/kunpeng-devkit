# 算子/配方资产 backlog

> 桶 4b 的配方需求与实战暴露的资产级修订登记于此。条目格式：来源 / 现象 / 建议动作 / 状态。

## SKILL-11 s2-encode 表契约（已修订 ✅ 2026-11-27）

- 来源：compress（without-arm→aarch64）迁移实战，4KB 块场景实测
- 事实修正：上游（v1.18.0 实证）**没有脏表路径**——amd64 用 sync.Pool 复用缓冲区但**每次调用入口 SIMD 清零**（encodeBlockAsm zero_loop），候选校验仅内容等值比较、无界检查；安全性来自"每次清零 ⇒ 表内全是当前 src 合法位置"。原条目"官方用脏表池+候选校验"表述有误
- 已落地修复（镜像上游）：arm64 内核入口 NEON 清零循环（TABLE_WORDS 标量，20 变体全 asm 通过）+ wrapper.go.tmpl sync.Pool 脏缓冲模式（池只省分配，清零在内核内每次支付）+ 差分模板（垃圾预填充表 vs encodeBlockGo 字节等同 + clean-vs-dirty 直比）
- 920B 实测：差分真机通过；档位效应 4KB 块 10B 档 **6061 MB/s** vs 错档 14B（256KB 清零）**2518 MB/s**（2.4×）——历史 +54~70% 与"清零表尺寸×调用频次"成正比，正确档位分派 + 池化零循环即为解
- 残余：历史 +54~70% 的完整归因（含 wrapper 侧实现差异）待真实宿主树集成后复核

## SKILL-12 huff0-decode 4X 8-bit 档（变体已补 ✅ 2026-11-27，真树收益待集成实测）

- 来源：compress（without-arm→aarch64）迁移实战
- 上游事实修正：1X 在 amd64 **无 8b 档**（单条参数化循环吃所有 tableLog——现有 h1x 即上游同构）；4X 有两条 asm 循环，阈值仅 actualTableLog ≤ 8 与 cap(dst)<800（fallback8BitSize）。原"1x/4x × 4b/8b/generic = 6 循环"计数含非 amd64 的 Go 档
- 已落地：skeleton-4x8.s.tmpl（每流每迭代 4 peek + 四字节合并 32 位存储，peekBits 仍运行时）+ wrapper.go.tmpl 分派模板（≤8→4x8，>8→4x，<800 回 Go）+ 差分模板（mirror oracle，tableLog 5/8/9/11 × 8 轮）
- 920B 实测：差分通过（两内核 vs 镜像全等）；合成微基准 8b vs generic 持平（合成流不充分体现合并存储收益）——4X/twain +20~35% 的真树确认待宿主集成后实测
- 状态：变体已入库，真树基准待集成
