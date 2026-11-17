# 普通 Plan 9 源码控制流图

阶段 2 在汇编来源分类后解析已确认的普通 Go Plan 9 源码，输出 `$WORK_DIR/asm_graph/cfg.json` 和 `cfg.md`。前者保存源码位置、指令、基本块、带类型的边和诊断，后者以相同基本块 ID 按函数画 Mermaid。长函数按源码顺序分图，跨图边保留目标块和行号。两份产物描述函数内的静态控制流，不替代汇编函数调用图、ABI 核查或实机覆盖证据。

## 阶段 1：准备独立提取器

源码路径中存在可能适用的普通 Go 汇编时，在执行阶段 2 的 Linux 主机准备提取器，需 Python 3.9 或以上。调用已经固定的辅助模块，使用独立的 Go 1.27.3 和 gasm-sdk v0.38.0。可用 `--build-go` 指定宿主 Go（若需要自动准备 1.27.3，启动版本至少为 Go 1.21）。准备只构建独立分析器，允许解析器和辅助 Go 的独立依赖获取，适用本次明确的联网限制。项目 `go.mod`、构建选项和锁定的 `PROJECT_GO` 全程保持原样。

```bash
python3 -B "$SKILL_DIR/scripts/plan9-cfg/prepare.py" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR"
```

仅在本轮返回 `status: available` 时，将返回的 `binary` 写入环境报告。默认产物是 `$WORK_DIR/build/plan9-cfg/plan9-cfg`，阶段 2 在同一主机调用。准备失败时报告实际原因，再继续依赖分析。独立调用阶段 2 可复用已准备的同版本工具，缺工具时直接报告 CFG 未生成。

辅助 Go 的 GOPATH、模块缓存和构建缓存均位于 `$WORK_DIR/build/plan9-cfg/cache/`。默认离线，可用 `--build-go` 选用已准备的辅助版本。有可用的共享模块下载缓存时，可将其 `cache/download` 目录作为只读 `file://` 代理。需要联网时按已有决定明确传入 `--goproxy`，需要在线校验或下载辅助工具链时也传入已获授权的 `--gosumdb`。辅助模块使用自己的环境配置，项目原有 Go 保持不变。

## 阶段 2：静态出图

在 `STAGE2_ASM_FILES` 内按已有有效构建文件清单、文件后缀、构建条件和来源证据区分 amd64 与 arm64。仅传已确认架构的普通 Plan 9 `.s` 文件。已有 Avo 等工具生成且直接由 Go 汇编器构建的普通 `.s` 可纳入。Sonic Native、CGO 汇编和来源未知文件不进入解析器。通用文件只有在证据支持相应配置时才分别加入两组。架构或实际文件选择未知时记入依赖报告。解析器不自行遍历项目，也不为确定文件选择运行构建系统。

```bash
# CFG_EXTRACTOR 取环境报告中本轮成功准备的工具路径。
# CFG_AMD64_FILES、CFG_ARM64_FILES 是从 STAGE2_ASM_FILES 核对得到的文件数组。
cfg_args=()
for f in "${CFG_AMD64_FILES[@]}"; do cfg_args+=(--amd64 "$f"); done
for f in "${CFG_ARM64_FILES[@]}"; do cfg_args+=(--arm64 "$f"); done
python3 -B "$SKILL_DIR/scripts/plan9-cfg/run.py" \
  --extractor "$CFG_EXTRACTOR" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
  --routes asm_graph/source-routes.json "${cfg_args[@]}"
```

已核实源身份时可附 `--module`、`--revision`。源码在项目根内用项目相对路径标识，显式传入的外部依赖文件保留其身份。输入文件决定本次范围。即使报告显示图内已解析，也要在依赖报告里另列未传入的源文件与原因。两组均空时跳过执行，按来源核对结果区分“无适用汇编”和“范围待核对”。

阶段 2 只运行已准备的提取器和 Python 渲染器。使用 gasm-sdk 的源码解析及受限预处理，按 `TEXT`、局部标签和转移指令分块。条件成立与不成立各有一条边，无条件跳转只有目标边，返回单列。无法从当前函数解析的目标、外部符号或不支持的源码形式保留诊断。解析器仅使用 Linux 和所选架构的预定义宏、本文件内宏及内置 `textflag.h`。其余头文件、无法由源码确定的额外宏和未解码的 `WORD` 等原始编码属于分析缺口。阶段 2 无下载、安装、编译或汇编步骤。

将生成状态、涵盖架构和文件数、未解析项及两个实际产物路径写入依赖报告。正常完成的图只表示已选输入的静态解析结果。部分成功时复用已解析函数并说明缺口。运行失败时注明本轮未生成，勿引用工作目录中早先的结果。

主项目存在普通 Plan 9 迁移或优化候选时，将本轮 CFG 及 Go 调用和共享状态线索交给[任务规划](plan9-parallel-migration.md#阶段-2-的任务交接)。CFG 缺失时附手工函数身份和源码证据。

## 后续阶段读取

阶段 4 扫描后按源文件、架构和函数定位所需条目。先对照 `source_sha256` 核对该文件与当前源码副本一致，再用基本块、分支条件及目标行核对算法循环、尾部、异常出口和模板适用性。只读取涉及函数或诊断，再按[基本块事实与语义检索](plan9-semantics.md)提取事实、落盘契约并检索模板。文件身份变化时以实际新源码重新核对对应路径，保留阶段 2 原图用于追溯。

`inspect` 的 `scope` 根据原图计算函数内回环。`loop_hints` 记录自然循环的 `loop:<header>`、块、支配关系确定的 `back_edges`、入口和出口，以及最近的外层循环 `parent`。按内层到外层组织。`cycle_components` 记录可达函数内控制流的循环强连通分量，含单块自环。`scc:<first-block>` 标识原图中的分量。去掉自然回边后，仍成环的成员集合以 `residual: true` 标记，原图中同成员集合沿用原 ID，内部新增的成员集合以 `residual:<first-block>` 标识。结合原图的边查看残余环的多个入口及状态交接。

两类记录的 `entries`、`exits` 和 `gaps` 都对应原图。循环包含 `TEXT` 入口时，另有 `kind: entry` 且 `from: null` 的隐式入口。按 `entries` 中不同的目标块判断多入口。已解析的局部调用可使目标块可达，回环计算沿函数内非调用边。`gaps` 标记循环内部未知转移及可能进入循环的未知边。跨 `TEXT` 的调用和跳转另交[任务规划](plan9-parallel-migration.md#规划与依赖)审核。

阶段 5 可用图找差分输入和待测分支，最终覆盖仍按实际交付二进制、运行路径和断言核验。阶段 6 在相关文件路径中链接本轮原图，并披露部分或未生成的范围。
