# SVE 路线验证目标库（实机测试用）

> 历史档案，来源为 `merge-duo@63be091`。下文保留当时的记录和建议。当前迁移中，已发现且可行的 SVE 路径仍须生成并在真实入口实测。

来源：`github-go-arm64-plan9-asm-top100.md`（2026-11-11 快照）筛选。榜单统计的是 arm64 侧文件，本 skill 的输入是各仓库成对存在的 `*_amd64.s` SIMD 汇编。

## 第一档：冒烟验证（先跑，验证 skill 流程契约本身）

| 仓库 | SIMD 内核（amd64 侧输入） | 验证目的 | 沉淀项 |
|---|---|---|---|
| junegunn/fzf | `indexbyte` 类字节索引（SSE2） | 最小整数 SIMD，半天闭环一个 | 流程契约跑通证据；fix_history 模板 |
| ~~sourcegraph/sourcegraph-public-snapshot~~ | 榜单扫描后仓库重构，2026-11-16 复核 HEAD 已无任何 .s 文件，**目标失效剔除**；其 FMA 点积归约用例由 semantic-router 的 `dotAVX2` 覆盖（四累加链 `VFMADD231PS`，恰好同时压测归约容差判定与 FMA 结构保真规则） | — | — |
| slackhq/nebula | `overlay/checksum`（整数归约） | 非对齐入口的标量 prologue 规则 | 对齐处理模板定稿 |
| gobwas/ws | `cipher_amd64.s`（mask XOR，带宽受限） | Skill 3 "NEON 对照组可能赢"分支实测 | per-kernel 择优首个真实案例 |
| vllm-project/semantic-router | `vecmath_amd64.s`（embedding 向量数学） | 逐元素 float，最理想 bitwise 用例 | 逐元素类判定标准校准 |

## 第二档：核心验证（有上游 benchmark，Skill 3 闭环的主要素材）

| 仓库 | SIMD 代际覆盖 | 验证目的 | 沉淀项 |
|---|---|---|---|
| klauspost/compress | s2/huff0：SSE4.2/AVX2 运行期分发 | **首选完整案例**：AVX2→SVE 全链路，benchmark 完整可对照 | sve-idioms 模板实战校准；Skill 3 打分权重定稿。**已完成（2026-11-16，920B 真机）**：matchLen 三候选（纯 VLA/8B 快路径/16B 快路径混合）真值全 PASS（Exhaustive n≤300 笛卡尔积 + Fuzz 20000 组）。长匹配纯 VLA +91%、短匹配全候选输标量基线（-3%~-16%）——按输入分布择优的反例边界案例，判定短匹配主导的 s2 不落地替换。回流：sve-idioms 快路径适用边界、Skill 3 微基准三档纪律、go116-word-encoding 尾部跳转裁剪缺陷。详见 compress/reports/fix_history.txt |
| minio/highwayhash | SSE4/AVX2；**且已有手写 SVE 版（`highwayhashSVE_arm64.s`）** | 双重：① 活的 SVE Plan9 先例，回答 P0-1"现实工具链路线"；② skill 生成候选 vs 手写 SVE 对比 | P0-1 路线证据；生成质量交叉验证基准。**已完成（2026-11-16，920B 真机）**：候选 C1 与手写性能持平（64K 5.20 vs 5.23 GB/s，<1% 噪声内）、真值全维 PASS；生成管线可用性得证。NEON 6.37 GB/s 领先 ~21%（32B 固定块+VL=256bit 谓词无宽度收益）。沉淀 2 个生成器缺陷修复（非置位 sub→静默 no-op、frame size 推算）+ 同进程基准纪律。详见 fix_history.txt 第二档条目 |
| cespare/xxhash | SSE2 + AES-NI | 最老代际输入 + crypto 指令边界 | 输入代际识别分支验证 |

## 第三档：复杂案例（按需，未随包下载，命令见下）

| 仓库 | 挑战点 |
|---|---|
| bytedance/sonic | SSE/AVX 混用、查表、跨 lane；23 个 asm 文件，候选覆盖度压力测试 |
| weaviate/weaviate | 量化 + 点积混合、float/int8 多类型——正确性分级多形态用例 |
| apache/arrow-go | bitmap/builder pack，bit 操作类 SIMD，考验 gather/谓词技巧 |
| consensys/gnark-crypto | 大整数 limbs 运算（非 SIMD 向量）——验证 skill 正确拒绝"伪向量"输入 |
| vitessio/vitess | highwayhash 宿主，验证同一依赖多 vendor 版本处理（内核同 highwayhash，可不单独下载） |

## 明确排除

syscall/系统调用 wrapper（x/sys、purego fakecgo、reflect2、callfn、delve fixture、wails doublecall）、原子操作（gvisor atomicbitops、vitess atomic128）——纯标量，走 4.2.2 常规流程，与 SVE 路线无关。"仅 vendor"的宿主项目（k8s/moby/containerd 等）不单独作目标，测其 vendor 内库的上游。

## 实机测试执行顺序

1. fzf 或 sourcegraph 冒烟 → 暴露 skill 流程 bug，回改 skill 文本
2. klauspost/compress s2 + highwayhash → P0 实验真值回填、Skill 3 打分函数定稿、sve-idioms 模板从骨架变实战校准版
3. highwayhash 生成候选 vs 上游手写 SVE 对比 → 交叉验证生成质量
4. 第三档按需

每个目标的测试结论按 SKILL.md 契约写 `fix_history.txt`，回流项：P0 真值、模板库修订、打分权重、正确性分级边界案例。

## 未随包下载的仓库（体积考虑），到实机按需克隆

```bash
git clone --depth 1 https://github.com/bytedance/sonic.git
git clone --depth 1 https://github.com/weaviate/weaviate.git
git clone --depth 1 https://github.com/apache/arrow-go.git
git clone --depth 1 https://github.com/consensys/gnark-crypto.git
```

> 注：bytedance/sonic 与 weaviate 体积较大，且核心价值（复杂候选生成）在 P0 门禁通过后才会兑现，故不占基础包体积。
