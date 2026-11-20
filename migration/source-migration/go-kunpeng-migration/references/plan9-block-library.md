# 普通 Plan 9 可执行指令规则与代码块模板

阶段 4 完成 DevKit 扫描后，对整函数模板未覆盖或可独立优化的区域使用本参考。模型分析完整函数的控制流、Go ABI、寄存器与 flags 依赖、字段布局及访存边界，再选择能够满足局部契约的片段。外部调用、非叶函数及未覆盖形式继续按 [完整函数迁移参考](../source-migration-scan/references/go-plan9-asm-amd64-to-arm64-reference.md) 处理。来源属于 Native 的生成物继续使用 `asm2arm_tool`。

## 检索和契约

阶段 4 使用 [`inspect`](plan9-replay-and-delivery.md#阶段-4-的检索与生成检查)进行实际迁移检索。以下命令用于单独查看资源和检查索引。

[代码块工具](../scripts/plan9_blocks.py) 使用 [块索引](../assets/plan9-arm64/blocks/index.json)。索引中的 `corpus_ids` 关联 [映射语料与资源术语](../source-migration-scan/references/plan9-corpus-integration.md#资源术语)，查询命中后一起读取源形式、完整条件、父子规则和证据。D/E/U 保留原语料含义，片段的实现和验证状态单独记录。

```bash
python3 "$SKILL_DIR/scripts/plan9_blocks.py" search --corpus-id V45
python3 "$SKILL_DIR/scripts/plan9_blocks.py" search prefix --kind block --feature asimd --feature sve
python3 "$SKILL_DIR/scripts/plan9_blocks.py" validate
```

`search` 按语义关键词、规则 ID、类型、Go 版本及可用特性筛选。先查看总命中数与截断提示，再加载候选。`validate` 核对目录、字段和语料关联，运行及性能证据按当前项目补充。

| 契约 | 组合时的用途 |
|---|---|
| 参数类型和约束 | 检查寄存器类别、立即数范围、寄存器互异等条件 |
| 输入、输出和破坏集合 | 检查片段是否覆盖宿主函数仍需要的值 |
| flags 约定 | 核对片段保留或改写的条件状态及消费者 |
| 语义条件 | 核对访存边界、字段偏移、特性分派和源算法约定 |
| `corpus_ids` 和验证状态 | 追踪转换依据及仍需完成的验证 |

支持结构化匹配的模板在同一块索引内填写 `region_match.family`、`isa` 和共享的 `required` 语义事实。可复用契约可登记空 `corpus_ids`；有原指令转换依据时继续关联真实语料 ID。现有 `conditions` 保留各实现的具体绑定与接入前提，匹配结果仍需复核才可组合。用 [区域匹配入口](plan9-semantics.md#检索与生成前交接) 查找同一契约的全部实现。

| 首批可复用契约 | 变体 | 关键差异或反例 |
|---|---|---|
| 有界首差异扫描 | `prefix-scalar`、`prefix-neon`、`prefix-sve` | 首差索引，全等返回长度；逐次可见副作用或必须保留中间掩码的扫描另作核对 |
| 双输入逐字节异或 | `byte-xor-scalar`、`byte-xor-neon`、`byte-xor-sve` | 每个字节独立；输出对任一输入必须完全同址或不重叠，排除错位重叠 |
| 无符号 64 位模宽求和 | `u64-sum-scalar`、`u64-sum-neon`、`u64-sum-sve` | 零初值、模 2⁶⁴、只暴露最终和；逐步饱和、逐步检查或中间结果可见需要其他实现 |

### 定宽整数和判定边界

- **带回绕的区间判断。** 先把源分支写成有类型的表达式，记录通过和拒绝各走哪一条边。`u32-wrapped-range` 对 `uint32(value-base) < uint32(span)` 使用 32 位减法，`CMPW span, scratch` 比较 `scratch - span`，`BHS outside` 在无符号大于等于时跳到拒绝出口。绑定实际的基数和跨度，并验证零跨度、起点前一个、起点、末个有效值、上界及跨零区间。寄存器高位可能带旧值时也要覆盖。
- **变量移位。** `u64-shift-left-zero` 用完整的无符号计数判定是否小于 64，生成 Go `uint64` 左移结果。测试计数 0、63、64、65 和高位为 1 的值，操作数至少含一个非零低位。移位结果并入累加器时，同时比较原有位和最终输出。源契约是 x86 掩码计数时沿用相应映射，如 `shift-right-u64` 的 SHRX 取计数低 6 位。有符号计数可能为负时，先保留源程序对负数的处理。宿主依赖比较标志时，另行维护活跃的 flags。
- **阈值的来源。** 从作出选择的源分支和本入口调用者确定阈值、单位及边界是否包含。一个格式能表示的最小值、实现选择进入快速路径的最小值可能不同。优先复用项目实际常量或生成的汇编常量；对有效域内的阈值前后各一项和阈值本身，核对选择的输出类型、消费量与续跑状态。

首批规则覆盖 `crc32c-word`、`lea-indexed`、`branch-signed-greater`、`shift-right-u64`、`trailing-zero-u64`、`zero-high-u64`、`increment-u32`。LZ77 组合另有 `lz77-input-position`、`token-cursors` 和 `literal-token` 片段。

- `zero-extend-u32` 对应 S05 和 S146 的寄存器形式，输出低 32 位零扩展的值，允许源和目的同址。带内存源的形式按语料核对读取范围。
- `mul-even-u32-to-u64` 对应 V128。在一个 128 位组内乘相同位置的第 0、2 个无符号 32 位元素，得到两个完整 64 位乘积。输出向量与输入分离，宿主另行处理可观察的 VEX 上部状态。

### 位缓冲的精确提交和宽写

在低位先出的小端位流到达实际 flush 点、规则是提交全部完整字节时，`bitbuf-commit-le-exact` 按字节数检查空间，只修改已提交前缀，满 64 位时直接写一个字。它适用于可见尾部和没有额外余量的输出。`bitbuf-commit-le64` 额外要求 `trailing_writes=private-discardable`：宿主已证明私有范围内允许临时改写，且运行时有完整 8 字节可写。比如只需提交 3 字节而后 5 字节对调用者可见，就选精确写。两块都返回写出的完整字节数和残余位，容量不足以满足各自写入条件时返回零并保持入口状态。两种实现按共同的 `packed-bit-buffer-commit` 语义选例，尾部断言随宿主合同选择。

## 组合完整候选

先按 [候选记录要求](../source-migration-scan/references/plan9-corpus-integration.md#阶段-4--5--6-的记录) 登记源函数、候选版本及整函数模板、代码块模板和指令映射三类的拟用或未命中等核对结果，再写宿主汇编或运行 `compose`。实际应用和组合失败均在该版本下追加。

在项目外工作目录准备完整的汇编与 Go 声明源文件。文件可用 `{{PACKAGE}}`、`{{FUNCTION}}` 绑定名称，汇编中的 `// BLOCK: crc` 指定唯一插入位置。模型负责源文件中的函数边界、参数/返回布局、分支和必要的调用及 GC 元数据。

组合配方中的 `asm_source`、`go_source` 相对配方文件定位。下面的 `crc` 示例假定宿主已经把本次 32 位数据装入 R0、当前 CRC 装入 R1，宿主在片段后使用 R1 的结果。`conditions_checked` 的内容应替换为本次项目的具体证据。

```json
{
  "schema_version": 1,
  "route": "plan9",
  "asm_source": "lz77_arm64.s.in",
  "go_source": "lz77_arm64.go.in",
  "blocks": [
    {
      "id": "crc",
      "template_id": "crc32c-word",
      "bindings": {"data": "R0", "crc": "R1"},
      "conditions_checked": {
        "crc32_available": "填写目标 CPU/OS 的 CRC 特性证据及入口分派位置",
        "crc_contract": "填写源 CRC32L 的数据和初值来源，确认原始 CRC32C 更新约定"
      },
      "live_registers": ["R2"],
      "live_flags": false
    }
  ]
}
```

`live_registers` 声明片段执行前后必须保留的宿主寄存器，`live_flags` 声明条件状态是否必须保留。片段输出应由输出契约表达。寄存器参数由模型结合全函数活跃性分配，索引中的互异约束也须满足。带内部标签的模板通过 `label` 参数绑定唯一前缀，工具检查函数内标签冲突，各槽位与配方实例一一对应。

```bash
python3 "$SKILL_DIR/scripts/plan9_blocks.py" compose \
  --recipe "$WORK_DIR/build/lz77-recipe.json" \
  --resource-plan "$RESOURCE_PLAN" \
  --phase 4 --route plan9 --package "$PACKAGE" --function "$FUNCTION" \
  --go "$PROJECT_GO" --go-version "$PROJECT_GO_VERSION" \
  --build-cwd "$PACKAGE_DIR" --encoding auto \
  --scope 'example/module:lz77' \
  --decisions "$WORK_DIR/reports/plan9_decisions.json" \
  --encoder "$ENCODER" --encoder-kind clang \
  --cache-dir "$WORK_DIR/build/plan9-encoding-cache" \
  --output "$WORK_DIR/build/lz77-candidate"
```

工具检查已声明的参数、约束、活跃值及槽位，并对完整候选执行汇编核验。`conditions_checked` 保存模型核对得到的证据，工具校验其记录完整性，模型仍须分析任意宿主代码和实际控制流。特别要检查窄寄存器写回、F/V/Z 重叠、跨块 flags、字段布局、指针别名、所有退出路径及跨调用状态。

## 复用 auto 和项目工具链

组合候选复用 [现有 auto 后端](plan9-template-library.md#实例化与-sve-编码)。项目实际 Go、`GOEXPERIMENT`、`GOARM64` 和目标包有效汇编参数共同决定支持情况。额外参数通过重复的 `--asmflag=ARG` 传入，保持项目工具链及构建约束。

从区域候选交接生成时，使用 `candidate --source-function ID --region REGION --template-id TEMPLATE` 绑定选中的模板，并传入该包的同一组构建参数。省略 `--template-id` 时，区域必须只有一个符合条件的 SVE 模板。

参数化的 SVE 指令若没有固定参考机器码，需要使用已准备的可信编码器生成独立参考，再与项目 Go 汇编器输出核对。工具准备沿用阶段 3 直接决定或统一委托。普通流程确认项目汇编器缺少所需形式时，WORD 使用匹配当前 scope 的第三阶段授权。迁移委托内新 scope 或编码器由代理自动选择、记录并派生精确授权，沿用[模板库授权接口](plan9-template-library.md#阶段-3-授权接口)，不因无逐项确认而跳过。明确禁止或真实范围/资源缺口按[无人值守规则](../SKILL.md#35-无人值守执行)处理。4.2.2 已委托的区域明确指定 WORD 时，`compose` 使用同一[专项编码接口](plan9-template-library.md#专项直接生成-word)直接生成并核验。配置错误、映射缺口和编码不一致应先定位解决。

生成清单保存源文件、模板和语料摘要，关联实例 ID、参数、条件依据、已发出的代码范围及摘要、编码模式和候选状态。迁移归档通过实例及源行和目标位置核对实际代码，指令映射另外记录语料 ID 和可执行规则 ID。接入项目时复用原接口与命名，分别核对 `_amd64`、`_arm64` 及旧 Go 支持的构建约束。

## LZ77 组合与验证

先核对完整函数和调用方的输入范围、token 余量、结构体布局以及返回 slice。`lz77-input-position` 和 `token-cursors` 处理游标，`crc32c-word` 和 `literal-token` 处理局部状态，前缀比较块返回有界匹配长度。CRC 能力与 SVE 能力分别分派。只有证明比较掩码等中间值在块外失活，才可按前缀长度契约替换整个比较序列。

阶段 5 使用项目原有 Go 版本进行构建、链接和运行验证。检查块级输入输出及整函数的返回偏移、token、哈希表、直方图和分块续跑，覆盖输入尾部、非对齐、重叠、输出上限和适用向量长度。精确差分采用同算法对照，其他压缩实现可用于往返、压缩率和吞吐比较。组合成功不替代整函数的算法与向量化评估。SVE、NEON 和标量候选按 [候选覆盖与选型](kunpeng-920b-performance.md#普通-plan-9-的候选覆盖与选型) 登记并在目标机器测量，按 [完成条件](kunpeng-920b-performance.md#普通-plan-9-的完成条件) 区分正常完成与阶段性报告。

验证代码、驱动、缓存、生成候选和原始结果放在项目外工作目录。沿用 `source_changes.txt`、`fix_history.txt` 和生成清单记录模板复用、模型补写位置、耗时和证据。修改后的组合候选需完成对应验证，历史语料与模板记录用于定位和筛选。
