# 普通 Plan 9 的 SVE 与 NEON 写法

阶段 4 按函数、区域、指令三层检索时，用下列契约核对候选。函数模板通过 `instantiate` 生成，代码块按绑定条件通过 `compose` 或相应的 `candidate` 入口接入。两者都沿用项目工具链的 `auto` 探测和 WORD 核验。查阅本页按“参考”记录，实际生成的资源按清单中的 ID 和源位置登记。[资源检索与记录](../source-migration-scan/references/plan9-corpus-integration.md) · [SVE 编码选择](plan9-template-library.md#sve-编码选择)

模型补写 SVE 区域时，生成器把通用边界段落及该区域源语义、指令或子区域匹配的写法放入实际请求。工作目录中的 `request.txt` 保留发出的正文，每次尝试的 `receipt.json` 保留请求摘要、所选段落 ID 与内容摘要；失败重试也可逐次查看。选中的段落供核对，模板是否实际用于生成以生成清单为准。

## 满向量循环与尾部

整函数模板 `vector-add-f32-sve` 对前 `min(len(dst), len(src))` 个元素执行 `dst[i] += src[i]`。两个访问区间须完全分离或从同一地址开始，较长目标切片的剩余元素保持原值。通过 `instantiate` 按该契约生成候选。[满向量与尾部加法模板](../assets/plan9-arm64/vector-add-f32-sve/kernel.s.tmpl)

<!-- sve-guidance: vector-bounds-tail -->
处理长度可变的输入时，以宿主契约规定的元素数或字节数确定读写上限。在进入短输入分支前初始化游标，从头处理时置零，续跑时使用调用方已提交的位置。长度、游标、比较和尾部谓词统一单位、有效位宽和有符号约定。只约定低 32 位的寄存器参与 64 位地址或边界计算前按源类型扩展。按当前线程实际的 lane 数推进，剩余元素用匹配元素宽度的谓词限制每次加载和存储。核对空输入、单元素、整向量前后、最后一次写入和返回的推进量。[目标机入口实测](kunpeng-920b-performance.md#发现-sve-路径后的执行要求) · [Linux SVE 与线程 VL](https://docs.kernel.org/arch/arm64/sve.html)

## 扫描、查找与重叠回引

<!-- sve-guidance: first-mismatch -->
首差或公共前缀可检索 `prefix-scalar`、`prefix-neon`、`prefix-sve`，它们返回首差偏移，全等返回长度。若先作标量整字比较，先证明两边的可读字节足够，向量部分从已确认相等的字节数继续。比较短匹配、长匹配和全等输入。

<!-- sve-guidance: find-any-two -->
查找两个字节中任一的首个或最后一个命中，可检索 `byte-find-any2-*` 或 `byte-last-any2-*` 系列。检查无命中时的哨兵、窗口两端、同一窗口多个命中及末尾不足一个向量。用反转谓词定位末次命中时，计数和回算原索引要覆盖反转后有效 lane 的位置。

<!-- sve-guidance: overlapping-backreference -->
从历史输出复制字节时，先证明距离为正且引用的历史已经产生。若采用“整批加载、随后整批写入”，每批最多复制 `min(剩余输出, 实际向量字节数, 回引距离)`，提交后再推进游标。用距离为 1、距离小于一向量以及重复跨多批的输入验证数据、已提交长度和续跑位置。具体循环按宿主契约生成。

<!-- sve-guidance: predicate-branch-progress -->
扫描、查找与回引块的寄存器、flags 及返回契约以代码块索引为准。比较或谓词测试之后的分支应消费产生该条件的 flags，验证时同时检查实际写入和推进量。[可执行指令规则与代码块](plan9-block-library.md) · [有界快路径与 Go 状态机](plan9-optimization-review.md#有界快路径与-go-状态机)

## 固定宽度、排列和归约

<!-- sve-guidance: widening-product -->
定宽的无符号宽乘可检索 V128 和 `mul-even-u32-to-u64`。按源分组核对参与乘法的 lane、乘积位宽及后续组合，在实际入口比较 NEON 和可行的 SVE 实现。[代码块绑定](plan9-block-library.md)

<!-- sve-guidance: grouped-permutation -->
查表或排列先核对索引来源及每个源分组的宽度。V73 中的 `VPERMPS` 读取向量寄存器索引，`VPERMPD` 的该形式读取立即数。可变 VL 下仍须保持原分组和索引越界语义。遇到未覆盖的形式时，在现有映射语料中查父规则、汇编器形式及其 ISA 来源。[指令映射与来源](../source-migration-scan/references/go-plan9-amd64-arm64-mapping.md)

<!-- sve-guidance: ordered-float-reduction -->
严格浮点归约按源契约核对乘法是否融合、舍入和归约顺序。需要顺序累加的点积可检索 `vector-dot-f32-sve`。多累加器或改变结合顺序的实现须有相应数值契约，差分覆盖有符号零、NaN 和舍入边界。[函数模板与接入条件](plan9-template-library.md#复杂函数与接入)
