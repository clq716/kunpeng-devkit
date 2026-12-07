# 天秤向量化建议接入（可选加速，按需读取）

> 适用场景：C 种子已按 [c-source-generation.md](c-source-generation.md) 落到 `$WORK_DIR/build/csrc/`（`c_seed_route` 为 `go2c`、`upstream-c` 或已修复的 `ghidra-decompile`），需要为 NEON/SVE 档取得向量化候选，或要基于候选继续优化时读取。`standard-kernel` 与 `short-scalar-plan9` 不适用。

## 1. 定位

天秤源码优化工具（命令 `tiancheng`）基于 Clang 做 C/C++ 静态分析，输出源码级的向量化改写建议。它不读 Go 与 `.s`，不编译，不测性能。本流程只把它当作 C 种子与 `asm2arm_build.py` 之间的候选来源：

- 输入：即将送编译的 freestanding 标量 C 种子的副本，加 C 入口函数名。
- 输出：应用建议后的新 `.c` 文件与 `result.json`；`*_arm64.s` 仍只能由 `asm2arm_build.py --mode SL` 生成。
- 缺工具、无建议或候选落选时，回到原路线：按 `*_briefs.md`、`playbooks/` 与 `building-blocks/` 手写 NEON/SVE。

## 2. 命令

```bash
S="$SKILL_DIR/scripts"
python3 -B "$S/tiancheng_vectorize.py" check-env --work-dir "$WORK_DIR" --preflight "$WORK_DIR/reports/preflight.json"
python3 -B "$S/tiancheng_vectorize.py" run --work-dir "$WORK_DIR" \
  --input "$WORK_DIR/build/csrc/${SLUG}_go2c_scalar.c" --c-func "$C_FUNC" --tiers neon,sve \
  --preflight "$WORK_DIR/reports/preflight.json" --project-root "$PROJECT_ROOT" --check-compile \
  -I "$SKILL_DIR/assets/plan9-arm64/building-blocks" -I "$SKILL_DIR/assets/plan9-arm64/templates"
```

| 参数 | 说明 |
| :--- | :--- |
| `--input`、`--c-func` | C 种子与入口符号；脚本只读取该文件，分析用的是副本 |
| `--tiers` | `neon`、`sve` 或 `neon,sve`（默认 `neon`）；`sve` 仅在 `preflight.json` 有 `sve_vl_bytes` 或传入 `--vl` 时执行 |
| `--enable-intel-intrinsics`、`--isa`、`--features` | 仅用于 `x86-intrinsic-c` 种子；天秤此时只出 SVE，读不到 VL 则不执行 |
| `-I`、`--header-root` | 头文件目录与搜索根，与 `asm2arm_build.py` 编译时所传保持一致 |
| `--strict`（仅 `check-env`） | 缺工具时退出码为 2；默认只返回 `tool_missing`，流程继续 |

产物在 `$WORK_DIR/build/tiancheng/<slug>/pass-<N>/`（种子副本、天秤原始 HTML/JSON、`result.json`）；应用后的候选 C 写到 `$WORK_DIR/build/csrc/<slug>_<tier>_tiancheng.c`，不得落在 `--project-root` 内。

## 3. 脚本对建议的处理

1. 只接受目标文件与种子副本同名、行号落在种子范围内的建议。
2. 多条建议按行号应用，范围重叠时只保留先出现的一条（`OVERLAPS_CANDIDATE`）。
3. 头文件按建议的 `add` / `replace` 处理，已存在则不重复添加。
4. `reinterpret_cast<T>(x)` 转成 `(T)(x)`；其余 C++ 语法记入 `warnings` 的 `CPP_SYNTAX_REMAINING`，由模型改写。
5. 建议改变了 C 入口函数签名或删掉入口定义时整条拒绝（`SIGNATURE_CHANGED`），ABI0 签名必须与种子一致。
6. 输出比种子多出非 static 函数时记 `NEW_NON_STATIC_FUNCTIONS`，此时 `asm2arm_build.py build` 必须显式传 `--c-func`。

## 4. 基于建议继续优化

产出建议只是起点，必须接着走完下面的步骤，全部受阶段 4 既有调优预算约束：

1. 送编译：候选 C 经 `asm2arm_build.py build --mode SL --tier <tier>` 生成 `*_arm64.s`，按 `stack_usage` 与 `-Rpass` 诊断修循环。
2. 过验证：`render-diff`、`render-guard`、`pkg --stage fast` 之后，候选用独立名字（如 `arm64-neon-tiancheng`，`tier` 仍为 `neon`）进 `plan9_verify_entries.py scaffold`，与手写候选同场 screen ABBA。
3. 读未覆盖项：`recognized_pattern` 为 0 时打开 `report_html`，读「潜在向量化」「不可向量化」的逐行检查信息，按其建议调整结构（内联助手、消除循环携带依赖、拆分条件分支）。
4. 再跑一轮：把调整后的文件作为新的 `--input` 重跑 `run`，结果写到 `pass-<N+1>`；输出文件名不与输入相同，也不覆盖输入。每个档位最多 2 轮，仍未覆盖的循环改由模型手写。
5. 落选调优：screen 未胜出时读 `plan9_verify_entries.py feedback`，在候选 C 上继续调优并重生，规则见 [plan9-operator-workflow.md](plan9-operator-workflow.md) 第 4 节。

天秤的建议未经任何验证，差分与保护页测试是判定候选正确与否的唯一依据。

- 正例（Good）：`--input` 指向 `$WORK_DIR/build/csrc/` 下的标量种子，签名校验通过后才送 `asm2arm_build.py`，候选与手写版本同场 ABBA。
- 反例（Bad）：对 `$PROJECT_ROOT` 或上游原始文件直接运行天秤；VL 未知时运行 `sve` 档；把 `sample_code` 手工粘进工作副本；跳过差分直接采用建议。

## 5. 异常降级

| 返回 | 含义 | 动作 |
| :--- | :--- | :--- |
| `tool_missing`（退出码 2） | 未检测到可运行的 `tiancheng` | 不阻断，按原路线手写 C；可在 `/opt/kunpeng-migration/manifest.json` 登记 `tiancheng` 路径或设 `TIANCHENG_BIN` |
| `no_candidates` | 天秤未给出可应用的建议 | 读 `report_html` 的未覆盖原因，或直接手写 |
| `failed` / `compile_failed` | 天秤非零退出、缺结果 JSON 或未过 `--check-compile` | 读 `error` / `compile_check.error` 修复后重试 1 次，否则改手写，不得编造 |
| `SVE_SKIPPED_NO_VL` | 未读到机器 VL，已跳过 `sve` 档 | 只取 `neon` 档结果；VL 明确后重跑 `sve` |
