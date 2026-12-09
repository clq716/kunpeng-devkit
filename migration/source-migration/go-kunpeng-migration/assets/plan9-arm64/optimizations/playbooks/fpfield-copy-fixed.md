# Playbook: 素数域定宽 limb 数组常数时间拷贝（`fpfield-copy-fixed`）

> 适用形态：函数名含 `gfp<位数>Copy`/`gfpCopy`/`copyGfp` 词干，签名为两个定宽 limb 数组，语义为按编译期位宽整块按位复制 `res = in`（元素位数与表示不变）；amd64 为四条 `MOVOU` 装载加四条存储（AVX2 路径为两条 `VMOVDQU` YMM 对），arm64 为多寄存器 `VLD1/VST1` 单条搬 64B 或成对 `LDP/STP`。常见于素数域元素赋值、蒙哥马利表示搬运与域元素字段的直线初始化。

## 1. x86 到 ARM64 的映射

1. 定宽块拷贝按 16B 寄存器对合并：amd64 `MOVOU`/`VMOVDQU` 成对序列对应 arm64 多寄存器 `VLD1 (R_s), [V0.B16, V1.B16, V2.B16, V3.B16]` 加 `VST1 [...], (R_d)`（一次 64B；32B 用双寄存器形式），见 `atoms/isa-mapping.csv` Y01；相邻标量 limb 对的 `LDP/STP` 合并形式由既有行 W04、W05 覆盖。
2. 装载与存储保持同序直线排列，中间不得插入会覆盖源寄存器的指令；块内地址不要求 16B 对齐，但寄存器列表须连续且不超过 4 个 16B 寄存器。
3. 拷贝不得引入分支或数据相关访存：耗时只取决于编译期位宽，与 limb 值无关；编译后复查未生成数据相关分支。

## 2. 档位设计

- 仅保留 scalar 档：定宽 4 到 48 limb 的整块拷贝本身就是 NEON 块搬移形状，编译期常量位宽经宏（`optimizations/skeletons/fpfield-copy-fixed/skeleton.h`）展开为直线装载存储对；没有可再分层的新档位，未经 920B 新旧对比不得新增档位。
- 运行时长度拷贝不属于本骨架：走 `mem_ops.h` 的 `kp_memcpy_inline`（指针加长度的泛化层，库内已有），不要把变长循环塞进定宽包装。
- 奇数 limb 数的尾 limb 用单字拷贝收尾；`nlimbs=0` 展开为空函数体。

## 3. 边界与校验

- `res` 与 `in` 完全重叠（自身赋值）合法且为无操作；禁止部分重叠；需要重叠搬移语义时调用方改用通用拷贝原语。
- 位宽绑定即契约：调用方用自身元素宽度实例化宏，不得把私有结构体偏移或全局符号引用带进叶拷贝。
- 差分 oracle 用纯 Go 逐 limb 赋值作参考，必须覆盖 0 limb、奇数 limb、全 0、全 1、最大 limb 值、自身赋值、1B 未对齐与 4KB 保护页边界。
- 运行时特性分派不得进入叶拷贝：arm64 保持单一路径，能力差异交给构建期或调用方；同一汇编路径只保留一个规范纯 Go 构建标签，防止回退漂移。

## 4. 复用边界与背景教训

- 本簇与同批 GF(p) 单元素拷贝簇是 param_only 位宽关系，已合并为同一个参数化骨架：4 limb（单元素）、8 limb（双段元素）、12/16/24/48 limb（更大塔元素）都是同一宏的不同绑定，禁止按位宽复制出多个几乎相同的拷贝函数。
- 不新增拷贝原语：指针加长度的通用拷贝语义已被库内 `kp_memcpy_inline` 完整覆盖，本资产只补定宽宏包装这一层；如未来确需专用双段拷贝原语，命名前先对 mem_ops 与 crypto_storage_ops 目录做防撞名检索。
- 上游两条 git 历史教训已泛化：其一，运行时特性分派的每一条路径都必须证明可用，一次非 AVX2 环境回退缺陷说明分派臂是高危点，叶拷贝保持单路径；其二，把逐 limb 标量搬运升级为全宽块装载存储是该家族的主要演进方向，定宽宏形状正是为了让成对合并保留下来。

## 5. 关联资产

- skeleton：`optimizations/skeletons/fpfield-copy-fixed`（固定位宽宏包装）。
- primitives：复用 `mem_ops.h` 的 `kp_memcpy_inline`（运行时长度泛化层），本簇零新增原语。
- 邻近算子：`fpfield-cmov-fixed`（条件覆盖）、`fpfield-cswap-fixed`（条件交换）与各 fpfield 算术算子；词干 gfpcopy/gfpNcopy/copygfp/fpcopy/fieldcopy 与 gfp2mul/mulu1 及 rdcp/modp/mulp/addp/subp/sulp/adlp/cmovp/cswapp 双向互斥（见 manifest.json 的 merge_hints）。
