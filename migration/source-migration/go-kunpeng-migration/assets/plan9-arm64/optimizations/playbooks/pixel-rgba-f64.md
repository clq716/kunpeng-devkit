# Playbook: RGBA 8 位像素块到 float64 四通道复制（`pixel-rgba-f64`）

> 适用形态：函数名含 `convertRGBA`/`convertNRGBA`/`rgbaToF64` 词干，签名为 `dst []float64` 加 `src []byte`，语义 `dst[4i+j] = f64(src[4i+j] * 257)`，处理像素数 `n = min(len(src), len(dst))/4`。通道按字节序原样复制，RGBA、BGRA、NRGBA（非预乘）字节流共享同一 kernel，只差调用方的通道解释。

## 1. x86 到 ARM64 的映射

1. 字节解包加宽：amd64 `VPMOVZXBD (SI), X0` 一条指令把 4 字节零扩展成 4 dword；arm64 基础 NEON 无单条对应，用 `VUXTL V1.H8, V0.B8` 加 `VUXTL2 V2.H8, V0.B16` 拆成两半，再逐级 `VUXTL/VUXTL2` 加宽到 dword（父行 V20 的多级扩展）。
2. ×257 全量程扩展：amd64 `VPMULLD k257<>(SB)` 广播乘；arm64 整数向量 `VMUL` 无 plan9 命名形式，用 `VSHLL $8` 加 `VUXTL` 零扩展再 `VADD .H8` 实现 `(b<<8)+b = b*257`（L01 同族技巧，见 `pixel-gray-f64` L02 行）。
3. dword 到 f64 转换：amd64 `VCVTDQ2PD X0, Y1` 直接向量转换；arm64 基础 NEON 没有 u32→f64 向量形式，必须 f32 中转两步：`UCVTF V0.S4, V0.S4`（u32→f32）加 `FCVTL/FCVTL2`（f32→f64）。值域 ≤ 65275 < 2^24 时中转无损；超过 2^24 的输入不得走该链，须退标量 `UCVTFWD` 逐 lane 直转（`atoms/isa-mapping.csv` L01）。
4. 命名表缺口：向量 `UCVTF .S4` 与 `FCVTL/FCVTL2` 均无 plan9 命名形式，手写汇编侧须按 ARM ARM 编码 WORD 并在门禁解码核对（sadd 批 T01 同类缺口先例）；C 内联走 `vcvtq_f32_u32 + vcvt_f64_f32/vcvt_high_f64_f32` 不受影响。
5. 存储布局：每像素产出 4 个连续 f64（32 字节），NEON 每迭代 4 像素 16 字节读入、16 个 f64 分 8 组 `VST1` 写出，读写比 1:8，属典型带宽受限流。

## 2. 档位设计

- scalar 档：逐字节乘 257 转 f64 的四连写循环，标记 `no_vectorize`，差分基准。
- neon 档（默认）：每迭代 4 像素，两级 `VUXTL` 加宽 ×257 免乘展开、`UCVTF+FCVTL` 两步浮点转换、8 组成对存储；主体 + 标量尾循环。
- 不设 sve 档：带宽受限顺序流，无预测化收益证据；补档须双档编译干净并经 920B ABBA 裁决。
- 两档只依赖 `<stdint.h>`（neon 另加 `<arm_neon.h>`），freestanding C99，全基础 NEON 无需特性宏。

## 3. 边界与校验

- 长度契约：`n = min(len(src), len(dst))/4`（按字节取小再除 4），`n = 0` 不写；只写前 `4n` 个 f64。
- 通道契约：不得做任何通道重排或预乘修正；NRGBA 与 RGBA 的字节流经此 kernel 结果逐字节相同。
- 值域契约：乘数固定 257；f32 中转链在本族值域内精确，差分 ULP 容差为 0。
- 别名契约：`dst`（f64，4n 元素）与 `src`（字节，4n 元素）按不重叠设计；同仓母本中两者类型不同宽，不存在精确别名形态。
- 保护页敏感：NEON 主体按 16 字节块读、64 字节 f64 块写，尾循环逐像素，不得越过 `4n` 边界。

## 4. 复用边界与路由互斥

- 本算子收敛 4 字节/像素到 4 f64 的通道复制展开。灰度单字节广播展开归 `pixel-rgba-f64` 的兄弟算子 `pixel-gray-f64`：本算子排除 `gray`，对方排除 `rgba`/`bgra`/`nrgba`，双向互斥。
- 16 位通道变体（`rgba64`/`nrgba64` 词干）是不同提取 kernel（u16→f64 无 ×257），已列入排除词，不得抢占。
- YCbCr（定点色度比）与调色板（`palette`）是语义不同的未来兄弟，词干互不相交。
- 与缩放族（`scale`/`resize`）互斥：缩放外层若沉淀为骨架，应引用本 kernel 为子算子。

## 5. 关联资产

- kernel：`optimizations/kernels/pixel-rgba-f64`（scalar + neon 两档，切片按 `(ptr, len)` 双槽展开，入口内求 n）。
- primitives：无新增；加宽链与两步浮点转换直接内联在 kernel 内。
- 指令映射：`atoms/isa-mapping.csv` L01（VCVTDQ2PD 的 f32 中转两步展开与命名表缺口说明，父行 V111）。
- 同域近邻：`pixel-gray-f64`（灰度广播展开，词干互斥）；`vector-add-f64`（浮点向量加）。
