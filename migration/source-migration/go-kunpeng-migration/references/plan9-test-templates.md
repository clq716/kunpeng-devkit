# 普通 Plan 9 语义测试模板

阶段 2 从源码登记已有的测试、benchmark、`testdata`、断言和可用的独立参考。阶段 4 结合[函数与区域契约](plan9-semantics.md#保存函数与区域契约)核对这些用例，再选择需要补测的行为。对同一入口的整函数实例化、代码块组合及手写候选，在首次生成前固定同一份差分方案。阶段 5 在隔离副本执行测试并按实际入口取证。Native 的黑盒验证走既有专用流程。

## 选择用例

比对实际入口、ARM64 构建约束、输入、断言及已知分派。登记被复用的完整 Go 测试名、源码及实际依赖的输入文件。测试通过同一个 Go 包装函数时，还需在阶段 5 核对进入了哪个汇编实现。已有测试可覆盖一个或多个用例，补测只添加缺失的行为。阶段 4 用选例结果记录复用证据，阶段 5 用执行日志记录通过、失败、跳过和未运行。

- 测实际函数时读取 `contract.semantic_facts`。测可独立验证的区域时指定 `region_id`，读取对应 `regions[].semantic_facts`。事实使用现有 `{value, evidence}` 格式，引用源码、CFG 或调用点。块模板的 `region_match.family` 可以提示查找哪组用例，实际选例依据当前语义和用例前提。旧记录不足时补充核对依据，或继续手工登记项目测试。
- 有界首差异扫描覆盖首位和末位不等、全等以及向量长度边界。区域全等时可能返回长度，公开函数的适配层可以返回 `-1`。同一输入按所测入口分别绑定参考结果。
- 逐字节 XOR 覆盖不重叠、允许的同址、向量边界和尾部哨兵。两次调用分别重建相同的别名关系和初值，比较输出及契约要求保留的范围。错位重叠仅在实际入口承诺处理时作为守卫及回退用例。
- `uint64` 求和覆盖空输入、尾部、极值及模 `2^64` 回绕。饱和或中间状态可观察的归约需要自己的契约和对照。
- 其余结构化块契约沿用块索引中的语义。双目标查找验证最早索引、相同目标字节、高位字节及尾部哨兵；等值计数验证全命中、全不命中和混合命中；ASCII 校验验证高位字节；`uint32` 最大值验证无符号边界。两个位扫描契约各测一个 `uint64` 寄存器值，含零、单置位、连续置位及离散位组合。`float64` 原地加、乘常量验证带符号零、次正规数、舍入和非有限值，并核对活动区间之外的哨兵。按已证明的 binary64 契约比较非 NaN 的位表示和 NaN 分类。
- `lz77-input-position`、`token-cursors`、`literal-token` 有区域专用用例。按[用例目录](../assets/plan9-arm64/tests/cases.json)登记原项目已核对的坐标、元素大小、容量、计数器和 token 布局事实。此处 `length=1` 表示一次区域调用，实际长度及位移由适配器设置。字面量计数器回绕只在原契约允许时选中。块级夹具提供局部状态证据，真实迁移仍核对压缩入口的调用契约和状态。
- 按已知向量宽度补长度边界，使用项目契约允许的长度。若已证明输入的元素数下限、上限或对齐倍数，将 `min_elements`、`max_elements`、`length_multiple` 随语义事实登记。例如通过守卫进入的区域可据实登记 `min_elements=8`。阶段 4 固定可比较的输入和种子。阶段 5 如核实了新的执行线程 VL，可用单独的临时测试文件追加用例，为受影响的可比候选统一复跑。

`select` 只读语义记录和复用清单，输出 JSON。先运行一次查看具体用例，再填入已核对的用例 ID 重新选择。省略 `--region` 时选择整函数。`--vl-bytes` 可重复提供已核实的 SVE 向量长度，`--max-elements` 可进一步限制本次选例的元素数。空输入用例需要 `permits_empty=true` 的证据。错位重叠守卫用例还需要整函数的 `shifted_overlap_guard=true` 证据。

复用清单的 `package` 和 `inputs[].path` 都相对于候选项目根目录。以下示例需将 `sha256` 替换为现有文件的实际摘要，并以首次选例输出中的用例 ID 为准。

```json
{
  "tests": [
    {
      "package": "pkg/scan",
      "name": "TestFirstDifference/AllEqual",
      "case_ids": ["prefix-all-equal-n1"],
      "evidence": "scan_test.go 的 AllEqual 用例经过默认入口，断言一个字节全等时返回 -1",
      "inputs": [{"path": "pkg/scan/scan_test.go", "sha256": "<实际 SHA-256>"}]
    }
  ]
}
```

```bash
python3 -B "$SKILL_DIR/scripts/plan9_tests.py" select \
  --semantics "$SEMANTICS_JSON" --reuse "$REUSE_JSON" \
  > "$WORK_DIR/scan.selection.json"
```

选例结果按具体输入列出 `id`、`scenario`、`length` 和 `seed`。先核对用例族共享的 `requires`，再核对单个用例的附加前提。`reuse` 表示已登记匹配的项目测试，`generate` 表示可生成，`pending` 表示事实尚待核对，`inapplicable` 表示与用例前提冲突。用例族由现有语义定出，`no_applicable_suite` 时按当前项目契约手工补测。逐指令映射规则仍用现有专项测试路径。

## 绑定待测入口与参考

按测试目标绑定实际包名和可调用的入口。包内符号可使用同包的临时测试文件。块模板单独验收时可通过合法宿主调用，或在独立验证夹具中用保持 ABI 的宿主包装组合。项目交付验证仍测试最终链接的实际入口。

参考取自独立纯 Go 实现、经核对的原实现或已知输出。差分适配器签名为 `func(length int, scenario string, seed int64) interface{}`。候选和参考用相同的长度、场景和种子分别构建输入。两个适配器返回用同一类型表示的观察值，包含相应返回值、输出缓冲区、预期状态或错误。对后续调用可能改写的输出取快照。归一化依据公开函数或区域契约。参考依据不足时记待核对。生成的差分骨架使用 Go 1.16 可用的语法和标准库，项目仍使用锁定的 Go。

优先复用入口、工作量和计时边界可比的已有 benchmark。已有代表性负载且确需补测时，提供 `benchmark` 绑定。准备函数签名为 `func(length int, seed int64) (run func(), reset func())`。`run` 执行一次实际入口，`reset` 在计时外重置输入，可为 `nil`。各候选采用同一份负载和计时方式。差分先通过，再按[现有性能测量规则](kunpeng-920b-performance.md#测量与接受)测量。

渲染绑定示例如下。`package_dir` 和 `target` 相对于候选项目根目录，适配器 `path` 相对于 `WORK_DIR`，`target` 可指向同包新增的 `*_test.go` 或该包 `testdata` 下的新文件。适配器中可以调用项目已有的 Go 参考或测试帮助函数。测试名应避开项目现有顶层测试名，包括已复用子测试的父名。全部复用的差分方案使用 `package_dir` 即可核对已有测试。

```json
{
  "package": "scan",
  "package_dir": "pkg/scan",
  "test_name": "TestPlan9FirstDifference",
  "actual": "testFirstDifferenceActual",
  "reference": "testFirstDifferenceReference",
  "reference_evidence": "独立逐字节参考按公开入口契约在全等时返回 -1",
  "adapters": [
    {"path": "inputs/first_difference_adapter_test.go", "target": "pkg/scan/first_difference_adapter_test.go"}
  ],
  "benchmark": {
    "name": "BenchmarkPlan9FirstDifference",
    "prepare": "prepareFirstDifferenceBenchmark",
    "workloads": [{"id": "short", "length": 32, "seed": 1}]
  }
}
```

传入实际候选副本 `PROJECT_ROOT`，以核对复用文件摘要及待添加路径。渲染结果和清单写入 `WORK_DIR/semantic-tests/`，stdout 给出清单、具名测试和归档输入的位置。重复提交相同的方案、绑定及文件内容时复用逐字节相同的产物。适用用例缺少绑定时由渲染结果标出待补项，已有匹配的测试仍可复用。

```bash
python3 -B "$SKILL_DIR/scripts/plan9_tests.py" validate
python3 -B "$SKILL_DIR/scripts/plan9_tests.py" render \
  --selection "$WORK_DIR/scan.selection.json" --bindings "$BINDINGS_JSON" \
  --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT"
```

阶段 5 核实了不同的线程 VL 时，可用同一函数、区域和版本的渲染清单作为 `--append-to` 的输入。它只排除清单中已具备生成文件或复用测试的用例 ID。补渲染时为新增文件使用新的 Go 顶层测试名。其他反例也可由模型另加新的 `*_test.go` 并按相同方式归档。

```bash
python3 -B "$SKILL_DIR/scripts/plan9_tests.py" select \
  --semantics "$SEMANTICS_JSON" --vl-bytes "$EXECUTION_VL_BYTES" \
  --append-to "$PRIOR_TEST_MANIFEST" > "$WORK_DIR/scan.append.selection.json"
```

## 有状态边界差分

适用于多次调用共用输入位置、输出缓冲、历史表或其他状态的候选。端到端输出错误、偶发不一致或下游查表越界时，沿生产者与消费者的交接逐次核对。

1. **固定失败代次与调用序列。** 在隔离副本重放失败代次，确认实际分派。保存确切输入或种子、输入摘要、分块大小及顺序、flush 等标志，以及触发配置和候选摘要。保留原始复现，缩小输入时保留触发所需的历史或前序调用。如果只找回最终补丁，说明缺失的代次及证据，再分别记录新复现和推断。
2. **在消费者读取前截获第一个差异。** 从相同输入及初始状态独立运行候选和对照，保留各自的合法别名关系。在生产者每次返回后、消费或复用缓冲前，检查消费位置、返回的缓冲起点及长度和容量、允许写入的范围与保留空间。按实际契约解析新写出的元素，检查标记、索引和回溯距离是否合法，并核对计数、历史更新及续跑位置。有指针返回时检查它与本次缓冲的关系。保存首个不符的调用序号、输入偏移、原始元素及下标、相关的调用前后状态和实际汇编入口。
3. **缩小到首次写错或交接错的位置。** 用有边界检查的独立实现检验生产者输出。用同一份已知合法的输出单独对照候选消费者和可信消费者。格式允许不同编码时，以独立解析或标准库还原的内容检查语义。中间值的逐项差分使用同一算法、初值和有效边界。沿 CFG 检查首次偏离前的写入、计数器、条件分支及 ABI 返回，如有必要只跟踪对应的调用和指令范围。
4. **把反例留给后续代次。** 修复后先复跑原反例和缩小后的用例，再按实际契约补测输入尾部、缓冲将满、单次写出多个元素所需余量、长记录拆分、历史回绕和跨块续跑。格式允许重叠回看时核对还原顺序。公开接口保证与分块无关时，用不同合法分块序列核对结果，并独立验证输出可被正确消费。保留修复前失败及修复后通过的记录，在目标机脱离调试器复验。

### 短匹配的提交与续跑

- 用可控输入和初始历史定位实际候选，分别构造最短匹配边界、标量比较宽度边界、比较范围内全等及可读尾部。例如边界为 4 和 8 字节时，用从 0 计数的首差位置 3/4 和 7/8 检查两侧，按项目合同调整长度及精确预期。
- 覆盖输出余量和原 token 预算恰好够用及不足、哈希碰撞与位置回绕。检查单项完整提交、首项零进展及已有提交后交回当前项。在原 Go 续跑前核对未提交项的桶、输出及计数，通过续跑后核对精确 token、输入消费、全表和计数。从真实入口证明批次提交过至少一个短匹配，适用时再检查公开输出及独立往返。 [短匹配融合合同](plan9-optimization-review.md#将有界短匹配纳入融合)

## 归档与阶段 5 执行

- 在 `source_changes.txt` 关联语义记录、选例结果、测试名和覆盖依据。按候选代次保存实际生成文件和验证记录。生成资产保存在 `WORK_DIR` 的验证副本，生产补丁只包含约定的业务改动。
- 将渲染清单的 `differential_tests` 和 `inputs` 接入候选配方。即使全部复用，`inputs` 也引用已冻结的实际测试文件或 fixture。将渲染清单的 `overlays` 写入 `verify.json` 以添加新增的 `*_test.go` 和 `testdata`。从项目根运行的验证项可使用清单的 `go_test_package`。已有测试直接取自验证副本，按已归档摘要核对。补测时合并原清单和新增清单的测试名、输入与 overlays，并按目标路径及文件摘要去重。`benchmark_tests` 走已有性能检查。
- 阶段 5 用项目锁定的 Go 和实际构建参数运行。具名测试须实际执行并通过。默认分派、回退及分支覆盖按[可达分支规则](plan9-coverage.md#实机执行取证)核对最终 ARM64 二进制。阶段 6 按候选代次汇总复用、补生成及待验证的用例，引用选例和实际运行记录。

重放字段和归档文件的位置见[候选归档与交付](plan9-replay-and-delivery.md#阶段-4-与-5-的候选归档)。
