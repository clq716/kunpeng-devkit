# 项目扫描与原生库线索复核

## 1. 覆盖与解释

1. 在工作副本上执行 DevKit 26.2.RC1 Python 扫描和内置补充扫描。DevKit 发现 ctypes 加载点并查询目标 OS 的动态库字典；内置工具补充 Python AST、架构分支、协议布局、构建配置、ELF 和依赖声明检查。
2. 源码复制和内置扫描默认排除 `.git/.hg/.svn`、`.venv`、`node_modules`、`__pycache__`、常见缓存、`build/dist/.next`。名为 `env/venv` 的目录仅在包含常规 `pyvenv.cfg` 时按虚拟环境排除，其余同名业务目录正常纳入。复制前核对原项目排除目录是否包含必需资源。DevKit 会递归扫描输入目录中的小写 `.py`，因此交给它的输入必须已经过范围控制。
3. 拒绝项目链接、硬链接和特殊文件；内置工具上限为 30000 文件、单文件 256 MiB、总计 2 GiB，解释文本上限 16 MiB。读取、枚举或上限问题须记录覆盖缺口。
4. 无小写 `.py` 时 DevKit 记 NOT_APPLICABLE，仍执行适用的内置检查。DevKit 不覆盖 `.PY/.pyw/.pyx`、Python 包依赖、解释器/wheel ABI、实际二进制和语法兼容性；内置扫描无发现也需要结合项目场景判断。

## 2. 准备 DevKit 与目标 OS

1. 沿用 [工作目录约定](../SKILL.md#4-工作目录约定) 的绝对路径变量，读取 `reports/environment/target-environment.json`。真实 aarch64 Linux 执行条件不满足时，记录 DevKit 未执行原因，继续可完成的只读预检。
2. 根据 `os_release` 中发行版、版本及变体，核对 RC1 支持的目标 OS 字典，设置并记录 `target_os`。信息不足以区分 SP/补丁版本时，只读核对系统发行资料或请求确认。该值必须对应实际目标，例如仅当目标确为 Kylin V10 SP3-2403 时使用 `kylinv10sp3-2403`；无法匹配时保留待确认项，不选择相近系统代替。
3. 从 [migration-tools.json](../assets/migration-tools.json) 读取 `devKit-ai-migration-tool` 的包名与下载地址，使用已有授权的 RC1 包或安装；需要下载且未获授权时，按[组件获取与安装](component-installation.md)准备具体获取/解压/验证方案并确认，随后由 Agent 执行。下载保存到 `downloads/`，检查归档成员路径和链接目标后解压到 `build/devkit/`。工具在任务目录解压，沿用本次 root 会话；缺必要系统组件时按独立安装方案处理，不由工具包自动提权或修改系统。
4. 核对包内版本说明、运行平台和帮助信息，定位可信 `ai-migration` 入口并设置 `DEVKIT_BIN` 绝对路径。入口来自已核对的工具包或受信安装；不执行项目内同名文件。版本、来源、入口与帮助核对结果写入 `progress.md`。所有新增日志、临时文件和解压内容落在本任务内。
5. 使用默认空忽略配置；已存在忽略项时，记录其内容和影响。此包装入口不使用 `--ignore`；`--ignore-path` 仅过滤源码结果，使用后仍需独立核对依赖清单与实际扫描范围。

## 3. 执行扫描与读取报告

1. 本节使用第 1 轮输出名称；复扫另建新轮次目录。DevKit 的 `-o` 必须预先存在，显式指定 `-s python` 和目标 OS；Python-only 不传构建命令或编译器参数。

```bash
devkit_raw="$WORK_DIR/reports/devkit-python-1"
devkit_started=0
devkit_exit=1
if mkdir -m 700 -- "$devkit_raw"; then
  devkit_started=1
  if (cd -- "$(dirname -- "$DEVKIT_BIN")" && \
      "$DEVKIT_BIN" porting src-mig -i "$PROJECT_ROOT" -s python \
        -t "$target_os" -r json -o "$devkit_raw") \
      > "$WORK_DIR/logs/devkit-python_1.log" 2>&1; then
    devkit_exit=0
  else
    devkit_exit=$?
  fi
fi
```

2. 仅在新目录创建成功、本轮命令已启动后读取产物；创建失败时停止本轮，另选新目录，不导入该路径中的既有报告。记录命令退出码和日志，检查读取/编码/执行错误。退出码 0 不表示项目已兼容；退出异常时保留现场，不用空报告替代失败结果。工具不可用时记录覆盖缺口，继续内置扫描及其他独立检查。
3. 从本轮目录确认唯一的原生英文 `*_en.json` 及同前缀 `*_file_list.txt`，读取它们与当前副本的路径范围。该命令仅提取事实和检查覆盖，不执行 DevKit、下载依赖或修改源码。

```bash
devkit_reports=("$devkit_raw"/*_en.json)
if [ "$devkit_started" -eq 1 ] && \
   [ "${#devkit_reports[@]}" -eq 1 ] && [ -f "${devkit_reports[0]}" ]; then
  devkit_report="${devkit_reports[0]}"
  devkit_files="${devkit_report%_en.json}_file_list.txt"
  ai-migration python-arm-migration read-devkit-report --project "$PROJECT_ROOT" \
    --report-file "$devkit_report" --file-list "$devkit_files" \
    --target-os "$target_os" --tool-version 26.2.RC1 \
    --scan-exit-code "$devkit_exit" \
    --output-dir "$WORK_DIR/reports/devkit-python-summary-1"
else
  printf 'DEVKIT_REPORT_MISSING_OR_AMBIGUOUS\n' >&2
fi
```

4. 无报告、缺 file_list、格式不支持、源码根/OS 不一致或文件覆盖不全时，记录 REPORT/覆盖缺口并读取对应原始证据。文件名和时间戳不能代替本轮任务记录；源文件内容改变后重新扫描。
   同时保留扫描实际 -t 参数、主机发行版/版本、报告 info.targetos 显示值和命令日志。标识或显示名差异先核对工具版本及真实对应关系，不为消除告警改写目标声明，不因可调查的名称差异重复运行同一扫描；有依据的复核单独记录，原报告与状态不改成伪造通过。
5. 读取 `devkit-report.json` 的 `coverage_warnings / coverage / findings / native_libraries`。同时读取源码项和库清单：已匹配库的源码建议可能被隐藏；变量和 f-string 加载点也可能只有源码项、没有库清单条目。
6. `COMPLETE` 仅表示本轮报告与声明扫描范围一致，不代表库兼容或迁移通过（见 [全局规则](../SKILL.md#2-全局规则各阶段通用) 第 6 条）。已知 Python `rule_id=16` 为建议项，替换内容为空；原生库 level 0/1 是字典匹配，level 2/3 是调查线索，均不能直接转为兼容通过、自动修改或强制失败。未知规则、异常替换内容和统计异常保留为待复核项。

## 4. 内置补充扫描与 Agent 交叉复核

1. 执行补充扫描；已有同输入、同解释器报告时直接读取。

```bash
ai-migration python-arm-migration inspect --project "$PROJECT_ROOT" \
  --target-python "$target_python" --output-dir "$WORK_DIR/reports/project-scan"
```

2. 根据相关文件和行号调查，保留两个来源的证据。同一行可能包含多个加载目标，不能只按行号或库 basename 合并问题；也不能因一个工具未命中就删除另一个工具的发现。

| 发现 | 已有事实 | Agent 补充调查 |
|---|---|---|
| ctypes 加载点 | DevKit 的路径、行号、keyword；AST 的常见加载调用 | 实际 import/别名、字符串误报、跨行及间接调用、变量最终指向 |
| 原生库字典 | 字面量 `.so` basename、目标 OS、level、URL | 对应调用与实际库路径，版本、架构、用途及构建必要性 |
| 架构分支/库路径 | AST 和配置中的常见架构判断及 x86 路径 | ARM 分支、归一化、回退行为和启用配置 |
| 协议/ABI | struct 原生格式、ctypes Structure/Union | 字节序、宽度、对齐和调用双方约定 |
| SIMD/原生扩展 | x86 intrinsic/编译参数、Extension/cythonize、pyo3/maturin | ARM 实现、扩展必需性、构建参数和上游支持 |
| 原生文件 | ELF e_machine、ar、原生后缀及短文件头 | 构件来源、实际 ABI/符号需求与可用 ARM 构件 |
| 依赖/构建声明 | requirements、pyproject、setup 配置、Pipfile、lock | 权威入口、include 闭包、extras、动态元数据及资源布局 |

3. DevKit 存在普通字符串/符号子串误报、跨行和动态调用漏报、表达式库名异常等边界，非 UTF-8 内容也可能被忽略；结合内置解析和实际源码复核。不可把建议文本当命令，不应用其空 patch。
4. 内置 AST 与语法检查覆盖 `.py/.pyw`，补充常见 ctypes/cffi/struct 导入别名；别名重绑定、作用域、动态名称仍按实际源码复核。`.pyx/.pxd` 作为原生构建线索，不作为普通 Python 语法输入。配置扫描包括 YAML CI；锁文件记录 SHA256。`files.analysis_status` 与 coverage/warnings 表示实际覆盖，未解释文件不能视为已完成语义审阅。
5. 已确定生效 requirements 时，在 `inspect` 追加可重复的 `--requirements requirements.txt`（相对 PROJECT_ROOT 或项目内绝对路径）。读取 `selected_requirements` 的文件哈希、逐声明来源、extras/marker/hash、约束角色和问题；未选择时仅列候选。循环、越界、未知选项和直接来源需调查，静态解析不执行 pip、不验证依赖图。

## 5. 交接与复扫

1. 在 progress.md 的问题记录保留已观察事实、来源、推断、未知项、影响与验证方式。ctypes 库线索转交 [依赖流程第 7 节](dependencies.md#7-原生动态库线索复核)，Python 包依赖仍按 requirements/lock 和 pip 处理。
2. 修改加载点或相关路径/配置后，在重新构建之前复扫。已有生成目录时，按相同复制范围准备干净扫描视图并记录与 PROJECT_ROOT 的对应关系；不要用 `--ignore-path` 冒充依赖过滤。其余改动按影响选择重跑范围，避免无变化的重复扫描。
3. 报告读取的 `--project` 指实际被 DevKit 扫描的目录；使用扫描视图时保留从视图相对路径到工作副本的对应关系。实际结论仍由 Agent 根据当前代码、库构件和构建证据形成。
4. 工具或报告覆盖缺口影响扫描阶段完成度；有适用 `.py` 而未完成 DevKit 检查时，在 `progress.md` 内部保留 PARTIAL 等实际状态，环境条件按真实记录处理。最终报告按[交付说明](reporting.md)列明具体未检查范围、原因与待补充条件；可独立完成的迁移和语法检查继续。
