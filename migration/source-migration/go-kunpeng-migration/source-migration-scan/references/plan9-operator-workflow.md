# 普通 Plan 9 的语义匹配与算子迁移

适用于阶段 3 已确认的普通汇编及其直接 Go 宿主。以下命令中 `SKILL_DIR` 是主 Skill，`WORK_DIR` 是项目之外的本轮工作目录，`PROJECT_ROOT` 是当前迁移源码树。一个工作目录中的图对应一次显式选取的源码集合。

## 阶段 4 生成图和盘点规则

完成 DevKit 扫描后，准备与项目 Go 分开构建的提取器。首次准备在 `WORK_DIR/build/plan9-cfg/cache/modules` 放好模块和固定 Go 工具链缓存，或通过 `--goproxy` 指定可用的模块镜像。已有本版提取器可直接传给运行入口。

```bash
S="$SKILL_DIR/scripts"
mkdir -p "$WORK_DIR/reports"
python3 -B "$S/plan9-cfg/prepare.py" --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR"
python3 -B "$S/plan9-cfg/run.py" --extractor "$WORK_DIR/build/plan9-cfg/plan9-cfg" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --amd64 "$ASM_FILE" --project-go "$PROJECT_GO"
CPG="$WORK_DIR/asm_graph/cpg.json"
python3 -B "$S/plan9_pipeline.py" coverage > "$WORK_DIR/reports/rule-coverage.json"
python3 -B "$S/plan9_pipeline.py" match --cpg "$CPG" > "$WORK_DIR/asm_graph/matches.json"
```

重复 `--amd64`、`--arm64` 纳入可达的直接符号目标。使用与所分析源码一致的 `--tags`、`--amd64-level`、`--cgo`。输出保留 cfg.json 与 cfg.md。生成时会重读汇编和已选 Go 宿主并核对摘要；源码树迁到其他路径时传 `generate --source-root "$PROJECT_ROOT"`。cpg.json 中的图、区域和 Go 声明分别保留源码坐标、摘要、活跃状态及未解析项。在完整函数中核对循环入口、零次迭代、尾部、返回值和宿主可观察的中间写入。

覆盖清单中，functions/blocks/test_suites 是原资产索引。operators.families 连接算子到其 function/region 实现，structures 与 atomic_blocks 分别记录宿主结构和指令片段。atoms 按稳定的 CSV ID 保留具体形式、父条件和目标展开。has-executable-forms 只覆盖 forms 所列的操作数形态，implementation-gap 是仍待实现的 D/E 项，corpus-gap 是语料未给足通用转换条件的 U 项。某个宽度、前缀或地址形式未列出时，继续记录缺口。助记符族简称单列为 family_names_without_encoding。整函数、局部块、宿主结构和原子展开分别登记。原子命中的 source_effects 列出读写、访存、未定义 flags 以及到达其消费者的定义使用边，生成时另行绑定目标寄存器和仍活跃的 flags。旧的语料关联和模板验证摘要用于溯源。

## 匹配、补证和生成

1. 先按操作数、位宽、前缀和连续指令识别原子。算子检索读取这些规则、寄存器定义使用和控制流边，并对整个替换范围核对契约。从 matches 取 function_id、match id、指令范围、候选及 requirements。函数、循环、完整块前缀分别使用 function、loop、chunk。coverage 列出准确的接管与返回边界；loop-with-tail 包括已证明的尾部，main-loop 记录主循环消费进度。规则归纳出的操作与实现 ISA 分开，一条标量源循环可召回多个 ISA。缺证的候选为 pending。
2. 对自动归纳无法确定的事实，核对项目的源码、调用点、前驱及退出路径。补证 JSON 使用 `schema_version: 1`，复制图的 `source_sha256` 和 `go_source_sha256`。每条 `regions[]` 提供 `function_id`、CPG 的 `region_id` 和 `facts`。事实按 `{"value":值,"nodes":[证据节点ID],"reason":"这些节点怎样证明这个条件"}` 记录。只需补当前结论用到的事实。对 matches 已列出的缺证项，用 `obligations[match_id][具体条件]` 登记 nodes、reason。用同一份 `--proofs` 重新匹配并生成。没有证据时保留原区域。
3. 用 recipe 将具体候选接回宿主。字段包括 `schema_version: 1`、`function_id`、`entry`（实际业务入口）、`candidate_id`、Go 包名 `package`、生成符号 `symbol`、目标 `features`、`reference`、`baseline`、`dispatch`、`host_evidence`（signature、bounds、effects）及 `components`。可固定 `cpg_sha256`。同一 recipe 内的替换范围必须互斥。
4. 整函数使用 function 范围，核对 Go 声明与目标模板的参数、结果和 ABI。签名不同或缺少声明时，在 host_evidence.signature_adapter 中指明真实包装入口及参数、返回值如何转换。整函数组件指定 `match_id/template_id` 和 `conditions_checked`（键为该函数模板的约束原文）。局部组件在 recipe 旁提供 `asm_source`、`go_source`。汇编每个 `// BLOCK: slot` 正好对应组件的 `id`。块的 `bindings` 逐项绑定 parameters，`conditions_checked` 的键对应块的 conditions，`live_registers/live_flags` 声明区域后仍要保留的目标状态。Go 和汇编宿主可用 `{{FUNCTION}}`、`{{PACKAGE}}`。仅做兼容迁移时用原子命中的 `instruction_id/rule_id`、bindings、evidence。宿主代码可保留未替换的控制逻辑。
5. 首版相邻融合支持同宽的逐元素浮点加、乘和字节 AND、OR、XOR，允许传递上一段产生的值。相邻循环融合使用 `template_id: fused-sve`。按命中的 fusion.parts 绑定两段的 spans、constants、counts 和 scratch，给出 label、fallback、done。fallback 对应覆盖原语义的续跑入口。只有证明相同执行域、可重排读写和中间状态之后才使用。生成代码为长度、重叠和尾部保留必要守卫。宿主维护仍活跃的 GP 寄存器、谓词、向量和 flags，核对模板声明的破坏范围。
6. 运行生成器。它重新匹配源码、绑定实现，检查完整目标汇编，输出独立候选目录与 candidate.json。目标汇编器支持的 SVE 形式发助记符，缺失形式默认发已核对的 WORD，同一函数允许混合。候选中记录各组件的目标行、逐行编码、符号内偏移、工具和对象摘要。在隔离的候选项目树中安装输出，按 candidate.json 核对摘要，并将实际 CPU 分派和保底路径接回入口。

```bash
python3 -B "$S/plan9_pipeline.py" generate --cpg "$CPG" --proofs "$WORK_DIR/proofs.json" \
  --recipe "$WORK_DIR/recipe.json" --output "$WORK_DIR/build/variant-1" \
  --go "$PROJECT_GO" --build-cwd "$PACKAGE_DIR" --encoder "$LLVM_MC"
```

若项目设置了包级 asmflags，逐项传 `--asmflag=参数`。真实项目、融合例和完整的绑定代码见[服务器验收程序](../../scripts/tests/test_plan9_cpg_acceptance.py)。普通汇编错误返回原诊断。SVE 运行能力由业务入口分派保证。

## 阶段 5 及 6

按实际业务入口复用现有 Go 测试及 benchmark。需要补测时，将匹配的语义传给选例器，用 `plan9_pipeline.py test-subject --cpg ... --proofs ... --match-id ...` 输出语义记录。用 `plan9_tests.py select --semantics ...` 选例；对局部区域另传 `--region <match_id>`。融合候选按各成员算子 ID 分别选例，最后用同一真实入口做差分。可传 `--reuse` 指向已覆盖用例的具名测试和输入摘要、`--vl-bytes` 指定实际 VL。核对后用 `plan9_tests.py render --selection ... --bindings ... --work-dir ... --project-root ...` 生成仍缺少的测试，按 manifest 的 overlays 安装到参与对比的各源码树。bindings 的 package_dir、package、test_name、actual、reference、reference_evidence 绑定项目内可调用的独立参考与实际入口。可写切片由两侧分别新建，差分返回值及写后状态。包含指针、map 或嵌套切片的可写宿主，可传 `"storage": "states"`，由两侧适配器分别列出状态根并检测共享可写存储。源契约允许时测空输入、VL 两侧、全相等/末元素失配、回绕及错位重叠。

验证清单按 `(package_dir, entry)` 唯一。以下为字段示例，项目测试名与路径换成实际值。tree 和 manifest 相对清单文件，install_dir 相对各源码树。已有 benchmark 可直接写函数名，包含多个 sub-benchmark 时自动按各个 workload 比较。

```json
{"schema_version":1,"entries":[
  {"package_dir":"internal/asm/f64","entry":"AddConst","tests":["TestAddConst"],
   "benchmarks":["BenchmarkAddConst1","BenchmarkAddConst10000"],
   "baseline":{"id":"base","tree":"baseline"},
   "candidates":[{"id":"sve","tree":"candidate","manifest":"build/variant-1/candidate.json",
                  "dispatch_tags":["plan9trace"], "dispatch_tests":["TestAddConstSVEDispatch"]}]},
  {"package_dir":"codec","entry":"readHeader","tests":["TestReadHeader"],
   "candidates":[{"id":"scalar","tree":"candidate","migration":"atom-only"}]}
]}
```

```bash
python3 -B "$S/plan9_verify_entries.py" plan --spec "$WORK_DIR/entries.json"
python3 -B "$S/plan9_verify_entries.py" run --spec "$WORK_DIR/entries.json" \
  --go "$PROJECT_GO" --matches "$WORK_DIR/asm_graph/matches.json" --output "$WORK_DIR/reports/entry-run"
python3 -B "$S/plan9_verify_entries.py" report --spec "$WORK_DIR/reports/entry-run/results.json"
```

在阶段 4 接入候选后，用 plan 输出逐入口功能清单及 benchmark 清单。run 或 report 可重复传入 --matches，将这些图的未采用和待补证事项并入阶段 6。只有本轮 manifest 的算子或融合组件已装入对应树时，stage 5 才比较真实入口。先跑具名功能和分派测试，再对功能通过的基线和候选轮换顺序采样。分派探针所需的标签放在 dispatch_tags 中，只用于具名分派测试；计时使用正常构建。SVE 候选还会在正常标签下链接真实包的测试程序，按符号和偏移核对机器字并保存 ELF 摘要。默认十轮，每个 workload 以配对符号检验和耗时中位数比判断方向。至少一个 workload 显著改善且没有显著退化时进入优选；多个合格实现继续逐对比较，无显著差异保留既有选择。保留不同规模之间的结果，便于决定是否另建带长度分派的候选。阶段 6 将 report 表及日志路径合并到迁移报告，未能生成/接入的匹配从 matches 的缺口另行记录。

## 服务器验收

在鲲鹏服务器用实际项目 Go、LLVM MC 以及本版提取器执行。多个 Go 版本可分别指定 `PLAN9_GO` 与 `PLAN9_EXPECT_ENCODING=native` 或 `word` 复核同一 SVE 形式。服务器脚本在新的工作目录生成项目副本，保留原项目源码。Gonum 验收将原有 TestAddConst 的具名输入及断言登记到选例器，只为缺失的边界生成差分用例。可重复指定 --vl-bytes 添加已知向量长度的边界；默认用例包含 16B 和 32B 边界。--vl-bytes 只控制输入规模，实测环境中的 VL 沿用阶段 1 的记录。

```bash
export PLAN9_GO="$PROJECT_GO" PLAN9_ENCODER="$LLVM_MC"
python3 -B "$S/plan9_atoms.py" check-cases --go "$PROJECT_GO"
python3 -B "$S/tests/test_plan9_crypto_atoms.py" --go "$PROJECT_GO"
python3 -B -m unittest discover -s "$S/tests" -p 'test_plan9_stages.py'
python3 -B "$S/tests/test_plan9_cpg_acceptance.py" --repos "$GO_CORPUS_REPOS" \
  --extractor "$WORK_DIR/build/plan9-cfg/plan9-cfg" --encoder "$LLVM_MC" \
  --go "$PROJECT_GO" --work-dir "$WORK_DIR/server-acceptance"
```

| 验收对象 | 服务器应核对的结果 | 证据入口 |
|---|---|---|
| 资产与原子形式 | 30 个计算模板、6 个结构模板、48 个局部块、9 个指令片段和 22 组测试可回溯。390 条语料区分计算形式、宿主元数据与 U 项。按具体规则收集匹配、反例、条件和目标汇编结果 | rule-coverage.json、check-cases |
| 密码与位运算展开 | AES、SHA-256 和有限域运算的生成代码在 Go 宿主产生已知结果，覆盖别名和掩码 | test_plan9_crypto_atoms.py |
| compress/zstd.matchLen | 保留有界首差位置、全部相等和分段尾部。复用 TestMatchLen，并验证经分派命中 SVE | graph-prefix 下的图、候选和入口测试日志 |
| Gonum f64.AddConst | 展开 SIMD 和标量尾部归入同一算子，整段准确更新切片。在同一入口分别比较长短输入 | graph-f64 的 stage5-results |
| Gonum CumSum、gVisor 原子 XOR | 前缀结果写入、原子内存效果分别排除不等价的归约和逐元素 XOR | graph-f64 和原子 XOR 的 matches.json |
| 相邻循环 | 相同遍历域的逐元素运算生成一遍循环。等址、错位重叠、提前退出和中间状态可见分别验证合法执行、回退或拒绝 | map_pair_amd64.s、graph-streams 下生成的候选和差分结果 |
| SVE 形式及链接产物 | 同一宿主可混合助记符和 WORD。普通语法错误须能定位；通过实际分派和链接符号偏移核对已选机器字 | test_plan9_stages.py、candidate.json、候选的 linked.json 日志 |
| 混合入口的测试分流 | 每个迁移入口有功能结果。同一入口已应用的算子共用 benchmark，兼容、仅原子和只命中未应用走功能验证；报告列出证据及结论 | plan、stage5-results/results.json、report |

按服务器这次运行的结果填写阶段 6。历史模板验证可作为来源引用。
