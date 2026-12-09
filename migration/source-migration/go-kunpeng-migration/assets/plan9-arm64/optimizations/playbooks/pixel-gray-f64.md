# Playbook: 灰度 8 位像素到 RGBA float64 四通道展开（`pixel-gray-f64`）

> 适用形态：函数名含 `convertGray`/`grayToF64`/`grayExpand` 词干，签名为 `dst []float64` 加 `src []byte`，语义 `dst[4i+j] = f64(src[i] * 257)`（四通道同值广播），处理像素数 `n = min(len(src), len(dst)/4)`。常见于图像缩放/编码管线把 8 位灰度通道升到全量程 16 位色阶后进入浮点行滤波（CatmullRom 等）。

## 1. x86 到 ARM64 的映射

1. 字节到 16 位全量程扩展：amd64 `MOVBLZX (SI), AX` 加 `IMULL $0x101, AX` 一条乘法完成 ×257；arm64 乘法无 257 立即数形式，标量侧必须先 `MOVW $257, R4` 物化常数再 `MULW R4, R3, R3`（32 位乘积取低 32 位，输入 0–255 无溢出）（`atoms/isa-mapping.csv` L02）。
2. 向量免乘展开：整数向量 `VMUL` 无 plan9 命名形式，用 `VUXTL V1.H8, V0.B8`（零扩展）+ `VUSHLL $8, V2.H8, V0.B8`（左移 8 位）+ `VADD V1.H8, V1.H8, V2.H8` 三条命名形式实现 `(b<<8)+b = b*257`，与 C 内联 `vmovl_u8(b) + vshll_n_u8(b, 8) + vaddq_u16` 一一对应。
3. 定点到浮点：amd64 `VCVTSI2SDL` 逐元素转 f64；arm64 标量为 `SCVTFWD`（i32→f64，命名形式），向量走 `UXTL/UXTL2 → UCVTF .4S → FCVTL/FCVTL2` 三级加宽链。值域 ≤ 65275 < 2^24，经 f32 中转无损。
4. 广播存储：amd64 `VBROADCASTSD Y0` 加 `VMOVUPD` 存 32 字节；arm64 `VDUP V0.D[0], V0.D2` 复制双 lane 后再 `VORR` 复制整寄存器，两次 `VST1.P` 写出 4 个 f64；C 内联用 `vdupq_laneq_f64` 每次生成一对相同 f64。
5. 该族母本每迭代只处理 1 字节（访存受限），NEON 档改为每迭代 8 字节产出 32 个 f64，吞吐收益来自转换与广播的向量化，不来自减少迭代内的访存次数。

## 2. 档位设计

- scalar 档：普通乘加循环，标记 `no_vectorize`，作为差分基准保持逐元素语义稳定。
- neon 档（默认）：每迭代 8 字节，`(b<<8)+b` 免乘展开、三级加宽、`vdupq_laneq_f64` 广播加 8 组成对存储；主体 + 标量尾循环。
- 不设 sve 档：写侧为 32 字节/像素的顺序流，带宽受限于 store 吞吐，无预测化收益证据；补档必须先双档编译干净并经 920B ABBA 裁决。
- 两档只依赖 `<stdint.h>`（neon 另加 `<arm_neon.h>`），freestanding C99，无 libc 依赖，全为基础 NEON 无需特性宏。

## 3. 边界与校验

- 长度契约：`n = min(len(src), len(dst)/4)`，`n = 0` 不写任何内存；只写前 `4n` 个 f64，`dst` 尾部越界元素保持原值。
- 值域契约：乘数必须是 257（0x101），把 8 位通道映射到 [0, 65535] 全量程；256 或 255 都会破坏 RGBA64 语义，差分必炸。
- 别名契约：`dst` 与 `src` 类型不同宽，按不重叠缓冲设计，部分重叠不在契约内。
- 差分 oracle：纯 Go `dst[4*i+j] = float64(uint32(src[i]) * 257)` 四连写即可，无查表；f64 转换精确（65275 < 2^53），ULP 容差为 0。
- 保护页敏感：NEON 主体按 8 像素块推进，尾循环逐像素，最后一块不得越过 `4n` 边界写。

## 4. 复用边界与路由互斥

- 本算子只收敛灰度单字节广播展开。`convertRGBA`/`convertNRGBA` 四字节通道复制归 `pixel-rgba-f64`（本算子排除 `rgba`/`bgra`/`nrgba`，对方对称排除 `gray`，双向互斥）。
- 同源文件常见 `convertYCbCr`（定点 Cb/Cr 到 RGB 加夹限），是语义不同的未来兄弟算子，双方词干互不相交，本算子排除 `ycbcr`。
- 16 位灰度（`gray16`）、灰度加透明（`grayalpha`）、调色板（`palette`）都是不同的提取 kernel，已列入排除词，不得由本算子抢占。
- 与图像缩放族（`scale`/`resize` 词干）互斥：缩放是外层框架，若未来沉淀骨架，应把本 kernel 作为其子算子引用而不是扩词干。

## 5. 关联资产

- kernel：`optimizations/kernels/pixel-gray-f64`（scalar + neon 两档，切片按 `(ptr, len)` 双槽展开，入口内求 n）。
- primitives：无新增；三级加宽与广播均为基础 NEON，直接内联在 kernel 内。
- 指令映射：`atoms/isa-mapping.csv` L02（字节 ×257 全量程扩展：标量 MULW 物化常数 + 向量 VUXTL/VUSHLL/VADD 免乘展开，父行 V17）。
- 同域近邻：`pixel-rgba-f64`（通道复制展开，词干互斥）；`vector-add-f64`（浮点向量加）。
