# 阶段 4—5：修改与构建验收

## 1. 迁移修改

1. 沿用 [工作目录约定](../SKILL.md#4-工作目录约定)，Agent 根据实际调用与配置在 progress.md 记录计划；复杂计划才另写 reports/migration-plan.md。逐项说明问题位置、已知事实、影响、修改或保留原因、验证方式；不要为无风险项目制造补丁。项目路径统一为 `PROJECT_ROOT`，实际 patch 和最终产物保存到 `output/`。
2. 已有授权内可以在副本修正有明确依据的生成目录、构建输出路径等配置。修改前确认唯一配置项、实际旧值、目标目录归属与引用方，并保存可审阅 diff。
3. 架构分支、库加载、协议、ABI、SIMD 或原生扩展存在语义问题时先调查。迁移任务不自动授权业务/原生语义重写；换库或放宽版本/lock 属取巧方式（见 [全局规则](../SKILL.md#2-全局规则各阶段通用) 第 5 条）。必要解释器、工具链、系统库和目录权限按[组件获取与安装](component-installation.md)形成具体方案，已有授权直接执行，新增安装/提权范围确认后执行；不从普通扫描推断这些许可。
4. 原生组件必需性不明保持 UNKNOWN。结合加载点、字典线索和实际构件复核，不能仅凭建议项或等级生成补丁。先调查合适 ARM64 制品及已获准的项目自身构建；能完成的由 Agent 处理并复查，不因原生类型直接转人工（见 [全局规则](../SKILL.md#2-全局规则各阶段通用) 第 3 条）。实际核查后仍需人工适配的事项，记录最终文件/行号或二进制路径、关联位置、调查范围、影响及所需材料，继续其他可处理工作。

## 2. 五个构建关卡

各关卡使用 `PASS / FAIL / REPORT / BLOCKED / SKIPPED / NOT_APPLICABLE`，分别表示通过、实际检查失败、未完成确认、前提不满足、因前置失败未执行、不适用。每项附报告/日志路径或未执行原因。先沿用 [主流程](workflow.md) 的目标环境结论，不能在 非目标架构环境出具 BUILD_PASS。

### 2.1 source_compile：目标解释器语法编译

1. 按主流程调用 `compile`，用所选目标解释器处理副本内纳入范围的全部 `.py/.pyw`，pyc 和该动作的 `compile-report.json` 写到 `$WORK_DIR/build/source-compile/`；不导入项目、不生成项目内 `__pycache__`。重跑使用新的编译输出目录。
2. 有文件且全部编译成功为 PASS，语法错误为 FAIL，没有 Python 文件为 REPORT。依赖不足不妨碍此关卡；不通过删除失败文件求通过（见 [全局规则](../SKILL.md#2-全局规则各阶段通用) 第 5 条）。

### 2.2 dependency_installation：离线依赖安装

1. 仅当 [依赖流程](dependencies.md) 已确认完整获准图、所有选定 wheel 的技术检查满足且复核事项按[安装判定](dependencies.md#10-复核提示与安装判定)闭环时安装。任务 venv 与原始解释器一致，声明、约束、extras 和候选不变。
2. 依赖阶段已完成实际安装并符合[环境原地采用条件](dependencies.md#9-依赖收敛检查复用与最小探针)时，核对当前安装集合，引用原有命令、退出码、制品及检查证据即可，不重复安装或伪造新安装报告。尚未安装或输入已变化时，使用依赖流程记录的变量执行相应安装，保存真实退出码。下例仅适用于支持 --report 的 pip；旧版安装省略 --report，另存实际安装清单并核对声明、约束、extras/marker 及传递关系，见[目标解释器](target-interpreters.md)：

```bash
"$pip_python" "${target_flags[@]}" -m pip --isolated --disable-pip-version-check \
  --cache-dir "$WORK_DIR/build/pip-cache" install \
  --no-index --find-links "$wheelhouse" --only-binary=:all: \
  --report "$WORK_DIR/reports/dependency-installation.json" -r "$deps_file" \
  > "$WORK_DIR/logs/dependency-installation_1.log" 2>&1
```

3. 退出码 0 且实际安装集合符合已确认图记 PASS。材料/来源不足时先完成具体获取方案及必要确认、下载和检查；用户拒绝/暂缓或真实条件无法满足才保留 BLOCKED。实际安装失败为 FAIL，明确零依赖为 NOT_APPLICABLE。安装本身不证明依赖可以加载；随后按[最小依赖/API检查](dependencies.md#11-最小依赖与-api-检查)验证选定接口，不启动项目。

### 2.3 pip_check：安装关系检查

1. 依赖安装成功后运行：

```bash
"$pip_python" "${target_flags[@]}" -m pip --isolated --disable-pip-version-check \
  --cache-dir "$WORK_DIR/build/pip-cache" check \
  > "$WORK_DIR/logs/pip-check_1.log" 2>&1
```

2. 退出码 0 记 PASS，否则 FAIL；未成功安装为 SKIPPED，明确零依赖为 NOT_APPLICABLE。它检查包元数据关系，不验证系统库加载和业务行为。

### 2.4 package_build：适用打包

1. 无打包项目记 NOT_APPLICABLE；有打包声明但后端、配置、布局、资源或构建依赖尚不明确，记 REPORT。不能省略资源或手工拼装简化 wheel 代替真实打包。
   纯 Python 只跳过不适用的原生构建，仍执行语法、适用的依赖检查和必需打包；构建命令及产物路径以实际后端为准，不固定为 `build/lib.*/*.so`。
2. Agent 读取 pyproject/setup 配置、后端要求与项目钩子，确认构建方式、资源完整性、目标版本与原约束。执行前审阅后端、setup.py 和自定义钩子；后端名称常见不等于本次代码已可信。需要动态元数据或导入时先追踪初始化副作用，仅执行已审阅且获准的构建链；未确认的副作用记录具体条件。
   首次完整构建前在 reports/build-preflight.json 列出预期安装资源、源码读取位置、包配置、包含/排除及实际文件存在性；动态配置由获准后端确认。MANIFEST.in、package_data 和 SOURCES.txt 缓存按本次后端版本核对，声明存在不代表已经入包。只有资源/打包声明变化、原生输入和工具链不变且后端可靠支持复用时，保留对象并由真实后端重新打包；不强制重编所有扩展，不手工补改 wheel。后端不能证明复用时重做相应构建。
3. 只有具体构建链和项目钩子已审查且已有授权、构建依赖已有检查通过且获准的 wheel（包括经审阅源码构建的产物）、语法检查已通过时，才在独立构建 venv 中离线安装这些工具并执行实际后端。构建工具与运行依赖分开记录，不自动扩展下载授权。
   缺构建 wheel、make/编译器/头文件时，Agent 按安装流程补齐可安装对象，再执行已审查的构建；“缺少构建依赖”本身不是把后续安装全部留给用户的理由。
4. 例如已确认可用 pip wheel 的项目，可在上述前提满足后使用以下命令；`build_python` 必须是任务内已准备好的独立构建解释器，如 `$WORK_DIR/build/build-venv/bin/python`：

   下例说明实际参数；长构建将等效命令或审阅脚本写入 [build-job 规格](long-builds.md) 执行，不能套用短检查超时。预检完成后再开始，构建期间不修改其相关输入。

```bash
"$build_python" "${target_flags[@]}" -m pip --isolated --disable-pip-version-check \
  --cache-dir "$WORK_DIR/build/pip-cache" wheel \
  --no-deps --no-index --no-build-isolation \
  --wheel-dir "$WORK_DIR/output/package-dist" "$PROJECT_ROOT" \
  > "$WORK_DIR/logs/package-build_1.log" 2>&1
```

   **注意 egg-info 污染源码树**：`pip wheel "$PROJECT_ROOT"` 会在 `PROJECT_ROOT` 内生成 `<pkg>.egg-info/`，随后被 `inspect`/`copy-project` 扫描进清单、污染证据。优先把源码复制到任务 build 目录再对其构建；若直接对 `PROJECT_ROOT` 构建，构建后执行 `find "$PROJECT_ROOT" -name '*.egg-info' -exec rm -rf {} +` 清理，并复查清单不再包含该目录，再进入 2.5 复查。CLI 侧 `collect_tree` 已把 `*.egg-info` 排除（见 `excluded_summary.build_artifact_dirs`）作为防御纵深，但 Agent 仍应清理以保持源码副本干净。

5. `--no-build-isolation` 不会禁止后端代码执行。第三方源码依赖按[sdist 路线](dependencies.md#8-同版本-sdist-与构建结果复用)单独准备；本分支处理项目自身打包。前提不满足时保留 REPORT，不尝试不同后端碰运气。
6. 成功生成后，用 `inspect-wheels` 对 `$WORK_DIR/output/package-dist` 的新产物做标签/元数据/原生检查，检查输出保存到新的 `$WORK_DIR/reports/package-inspection`；Agent 再核对文件清单、入口、资源与声明是否完整一致。全部满足才记 PASS；实际构建失败记 FAIL；语法失败导致未执行可记 SKIPPED。
   优先复用相同指纹/目标/工具依据的已有静态原生检查及 wheel 缓存；仅缺失、失败或依据变化时补充解包/readelf/ar 调查。必要的实际系统库定位与最终产物核验仍执行，缓存不代替它们。

### 2.5 native_artifacts：副本和产物复查

1. 修改后或首次副本验证时，在新的输出目录扫描实际副本：

```bash
ai-migration python-arm-migration inspect --project "$PROJECT_ROOT" --target-python "$target_python" \
  --output-dir "$WORK_DIR/reports/workspace-scan"
```

2. 比较计划与实际修改，核对 `native_artifacts / findings / warnings` 及过程记录中的原生复核依据。同时核对已定位的构建必需外部库；字典匹配不能作为实际库兼容证明。无适用原生构件且必要性已明确时可记 PASS；存在相关构件时，须有实际架构和风险复核证据。
3. x86 ELF、ar、其他或未知原生格式记 REPORT。ELF 头不能证明 ABI 或指令集需求满足；未知风险保持未解决。项目打包生成的 wheel 也需复查，不能仅根据文件名断言兼容。
   ar 的逐成员检查和 ELF 的位宽/字节序/系统需求见 [原生复核](native-review.md)；即使头匹配，仍须调查语言接口、NEEDED 和实际构建相关性。构建通过须有真实退出码、预期产物及其复查，不依赖日志是否出现 error 字样。

## 3. 最终结论

以下状态仅用于 `progress.md`、过程证据和内部续作判断，不作为最终用户报告的整体项目标签。报告按[交付说明](reporting.md)呈现已完成迁移、人工适配位置、待补充条件与真实验证事实。

| 结论 | 判定 |
|---|---|
| BUILD_PASS | 真实 aarch64 Linux，输入/扫描范围明确；全部适用关卡 PASS，不适用项有依据，且无影响本次构建的未解决事项 |
| PARTIAL | 完成了部分有效检查，但缺 wheel/约束材料、打包未确认、适用的 DevKit/补充扫描覆盖不完整或构建相关架构风险未解决 |
| BLOCKED | 必需目标/输入/执行条件不成立，当前无法继续主要构建流程；列出仍完成的独立检查 |
| BUILD_FAILED | 已获准且具备前提的实际安装、编译、pip check 或打包执行失败 |

1. Agent 根据检查证据、覆盖和实际处理结果保留内部判断；原始诊断、退出码、未执行原因不得删除或改为通过。
2. 内部 BUILD_PASS 只说明本次实际构建检查，不等于可导入、运行、业务正确、性能达标或可上线。交付不能因一个检查问题停止全部可独立完成的迁移，也不能把尚需适配的内容概括为已经全部完成。
3. 最终报告使用[报告模板](../assets/final-report.md)的四部分结构，说明具体发现的位置、原因、调查和后续行动，不用整体构建状态代替内容；异常仍按[调查流程](diagnostics.md)处理。
