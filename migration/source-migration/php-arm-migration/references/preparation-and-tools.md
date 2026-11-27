# 准备与工具

## 1. 输入与目录

1. 目标验收环境是 Linux aarch64，需预构建的 `ai-migration` 工具和目标 PHP CLI；Composer 项目需 Composer 2.x 和锁文件，原生扩展按需使用 phpize、php-config、make 和开发库。缺少这些组件时，Agent 按[组件获取与安装](component-installation.md)确认后补齐；prepare 的引导条件为 `ai-migration` 可执行与目录权限，其余组件可在任务创建后准备。
   任务开始记录实际加载的 Skill 绝对路径/版本，并读取发布包中与 `ai-migration` 可执行文件同级的 `VERSION` 文件记录工具构建版本；`VERSION` 缺失或实际构建不在 [assets/migration-tools.json](../assets/migration-tools.json) 的 `accepted_versions` 中时按旧构建处理，避免同名旧副本造成行为差异。assets 的 `version` 是当前发布基线，`accepted_versions` 列出已验证兼容的构建；不在其中时不按版本号推断能力，对本次要用的能力逐项执行 `--help` 自检：

   | 能力 | 自检判定 | 缺失时 |
   |---|---|---|
   | 报告覆盖 | `render-report --help` 含 `--force` | 归档旧报告代替原地覆盖 |
   | 报告输入路径 | `render-report --help` 说明相对 `--input` 按 `--work-dir` 解析 | 传绝对路径，或在任务目录内执行 render-report |

   缺必需能力的旧构建不得用于对应步骤；改用 assets 指向的构建，或记录为待补充条件。只按阶段读取参考文档；长构建见 [build-job](long-builds.md)，摘要用 summarize --report，最终 Markdown 报告必须实际调用 render-report --input（见 [全局规则](../SKILL.md#2-全局规则各阶段通用)）。
2. 先按[主流程的工作目录约定](../SKILL.md#3-工作目录约定)确定 `TASKS_ROOT`、`SOURCE_ROOT`、`TASK_ID`、`WORK_DIR` 和 `PROJECT_ROOT`。原项目与任务目录不能互相包含，任务目录必须不存在且仅执行用户可写。原项目在复制期间保持静止；脚本默认拒绝符号链接、硬链接、重解析点和不可读目录（防链接逃逸/环攻击）。

   合法符号链接需跟随时，给 `prepare` 传 `--dereference`：解析链接目标并按目标内容复制，仍拒绝重解析点与硬链接，并守卫符号链接环。其语义匹配 `rsync -aL`——目标可能位于 `--project-path` 之外，由调用方显式 opt-in，确认这些外部目标确属本次交付范围后再用。若不便用工具跟随，可在外部暂存后再准备：

   ```bash
   rsync -aL --exclude=.git "$SOURCE_ROOT"/ /staged/<源码目录名>/
   ai-migration php-arm-migration prepare --project-path /staged/<源码目录名> --work-dir "$WORK_DIR"
   ```

   注意 `workspace.json` 的 `source_root` 记录的是解析后的 `--project-path`（暂存副本或 `--dereference` 后的入口），不保留暂存前的原始路径；需要追溯原始来源时记入 `reports/analysis.md`。

   `prepare` 失败时半成品 WORK_DIR 按设计保留以供检查，重试前必须删除（重跑被 `WORK_DIR_MUST_BE_NEW` 阻断，错误信息列出残留路径）。
3. 在目标主机执行下列命令，由 `prepare` 创建任务目录和源码副本。它接受的 `--work-dir` 是整个任务目录：

```bash
ai-migration php-arm-migration prepare --project-path "$SOURCE_ROOT" --work-dir "$WORK_DIR"
PROJECT_ROOT="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["project_root"])' \
  "$WORK_DIR/reports/workspace.json")"
```

4. `prepare` 将源码复制到 `WORK_DIR/source/<源码目录名>/`，不运行项目代码；原项目自身作为对照。复制时不包含根 `.git`，保留其他普通源码、配置和已有依赖。读取 `reports/workspace.json` 中的 `task_id/source_root/work_dir/project_root` 核对真实路径后，再进入[主流程阶段 2](../SKILL.md#6-阶段-2扫描并定位风险)。

```text
TASKS_ROOT/
  <源码目录名>-<YYYYMMDD-HHMMSS>/       WORK_DIR；重名追加 -2、-3
    source/<源码目录名>/               PROJECT_ROOT；真正的迁移目录
    reports/workspace.json            任务标识、原始/副本路径与复制规模
    reports/analysis.md               Agent 维护的问题、范围与进度
    output/migration-report.md        最终 Markdown 报告
    output/migration.patch            迁移补丁
    output/build-artifacts/           交付构建产物
    downloads/                        已提供或经确认下载的包与制品
    build/                            依赖暂存、缓存与隔离编译目录
    logs/                             实际命令和各轮输出
    backups/                          修改前相关文件备份
```

初始化变量示例（任务根先确认可写，prepare 前不要创建 WORK_DIR）：

```bash
TASKS_ROOT=/opt/kunpeng-migration/source-migration/php-arm-migration/tasks
SOURCE_ROOT=/absolute/project
SOURCE_NAME="$(basename -- "$SOURCE_ROOT")"
TASK_ID_BASE="${SOURCE_NAME}-$(date +%Y%m%d-%H%M%S)"
TASK_ID="$TASK_ID_BASE"
task_suffix=2
while [ -e "$TASKS_ROOT/$TASK_ID" ] || [ -L "$TASKS_ROOT/$TASK_ID" ]; do
  TASK_ID="${TASK_ID_BASE}-${task_suffix}"
  task_suffix=$((task_suffix + 1))
done
WORK_DIR="$TASKS_ROOT/$TASK_ID"
PROJECT_ROOT="$WORK_DIR/source/$SOURCE_NAME"
```

## 2. 静态扫描

1. 目标 Linux 主机执行：

```bash
ai-migration php-arm-migration scan --project-path "$PROJECT_ROOT" \
  --environment --output "$WORK_DIR/reports/scan-before.json"
```

2. 无目标环境时省略 `--environment`。静态扫描可在其他平台用于前期分析，其结果不能替代目标 Linux ARM64 的环境验收。
3. 源码特征、构建入口与原生扫描覆盖任务内普通文件，包括 vendor、实际 vendor-dir 和 node_modules；所有命令均排除根 .git。大文件、未知格式和结果截断明确记录，不因目录名称认定无需分析。
4. 重点读取以下结果，不将扫描状态当成构建结论：

| 结果 | 用途与限制 |
|---|---|
| project | PHP 文件、架构分支、FFI、外部执行等标记；按行号复核语义 |
| composer | 根声明、锁定包、开发包、平台覆盖、实际 vendor-dir、installed.json、文件哈希和 autoload 索引；结构解析、锁一致、真实平台和安装完整性分别记录 |
| build | 构建入口和架构设置；不执行，也不决定是否必需 |
| binaries | ELF/PE/Mach-O/ar、文件哈希、系统需求、静态 PHP build ID 与未解包归档；不证明完整 ABI |
| environment / extensions | 实际 PHP 版本、模块、ini 路径、工具路径；扩展存在不等于版本约束满足 |

5. 检查 `files`、源码逐文件 `coverage`、`signals_truncated`、`skipped_code_count`、`indicators_truncated`、`skipped_entries` 和归档清单。源码单文件默认最多读 512 KiB、展示标记最多 300 条（可用 `--max-findings N` 上调，见[报告视图](report-views.md)的覆盖缺口恢复）；达到上限仍继续枚举和记录后续文件覆盖。对截断、未读或编码替换内容补充调查，保留证据。4 MiB 上限（`MAX_JSON_FILE`）限的是经 `read_json` 的 JSON 读取（composer.json、installed.json 等）；scan/lint 的输出文件无字节上限（写完整结果）。过大或损坏 JSON 输入明确记录；installed.json 错误进入 Composer issues，不冒充空依赖。
6. 多 PHP 版本时，`ai-migration php-arm-migration scan --environment --target-php /可信绝对路径/php --phpize /可信绝对路径/phpize --php-config /可信绝对路径/php-config` 显式绑定所选工具；静态 scan 不接受这些执行参数。Agent 先核对来源和已有授权，脚本拒绝相对路径、不可执行或可被其他用户改写的工具。缺少可选原生工具不自动阻断纯 PHP 项目。

## 3. 批量语法检查

1. 在目标 Linux 主机执行，自动选取可信系统 PHP，读取目标 CLI 的解析设置，再逐文件运行 `php -n -d short_open_tag=<目标值> -l`：

```bash
ai-migration php-arm-migration lint --project-path "$PROJECT_ROOT" \
  --output "$WORK_DIR/reports/lint-final.json"
```

2. 逐个检查所有 `.php/.inc/.phtml`，包括 vendor；不加载项目 autoload、不执行应用。检查结果保留每个文件对应的命令、退出码和输出。
3. 默认最多并发 4 个检查进程，可用 `--workers 1..4` 调整；单文件默认超时 12 秒，可用 `--timeout 1..60` 调整。单 PHP 文件超过 64 MiB 记为 BLOCKED；没有 PHP 输入时也为 BLOCKED，不能声称语法通过。
4. 工具用 PHP 内置函数只读取得目标 `short_open_tag` 与 `zend.multibyte`，不运行项目。短标签值显式传入 lint；不能取得配置或启用多字节解析时，工具保留阻断，Agent 使用所选目标 PHP、等效编码/扩展配置完成逐文件 `-l`，保留命令和结果。配置不等效的语法检查不能作为 G4 通过证据。
5. 目标 PHP 已显式选择时，lint 同样传 `--target-php`，避免回到系统默认 PHP。完整 lint 包括依赖，不启动 autoload 或应用。
6. `lint` 接受可重复 `--exclude GLOB`（fnmatch 匹配相对 `PROJECT_ROOT` 的 POSIX 路径）排除文件；被排除文件报 `EXCLUDED` 状态，不计入 PASS/FAIL 门禁，结果含 `excluded_count`。用于故意语法 fixture（如旧 PHP 可解析但当前 `--target-php` 失败的遗留模板）：排除只把它们移出门禁，不声称通过；排除理由记入 `reports/analysis.md`。示例：`--exclude 'tests/fixtures/legacy/*.php'`。全部 PHP 文件都被排除时聚合为 BLOCKED，不误报通过。

## 4. 输出、边界与脚本异常

1. 三个命令默认最多 25000 个文件、2 GiB；按项目规模使用 `--max-files` / `--max-bytes` 调整，不通过删源码满足限制。
2. `scan` / `lint` 的输出文件必须在被扫描目录之外，且不得存在。复查时使用新的文件名，例如 `scan-after-2.json`，保留之前结果。
3. 退出码：0 表示命令完成（lint 还要求全通过）；1 表示语法检查失败或受阻；2 表示工具或输入错误。扫描成功后仍须逐项处理结果中的平台问题、风险和覆盖缺口。
4. 内置 PHP 观察与语法工具从 `/usr/bin`、`/usr/local/bin`、`/bin` 查找 root 管理且不可被普通用户改写的系统工具。使用多个 PHP 版本或经用户确认的用户级/任务内 PHP 时，显式核对所用绝对路径、来源、版本和架构；内置工具未选中该路径时，由 Agent 使用该 PHP 完成等价观察及完整文件语法检查，保存命令和退出码，让 Composer、phpize、php-config 使用同一目标工具链。
5. 工具执行失败时，核对输入路径、权限、文件规模和所需命令；缺组件时按[安装确认流程](component-installation.md)由 Agent 补齐，再使用新输出文件重新检查。改用等价命令时保持原有范围并保存输出和退出码；实际权限不可用、用户拒绝或无法取得结果时记录阻断。复制失败后使用新目录重新准备源码副本。
6. 修改、环境切换或中断后，按[验收与恢复](acceptance-and-recovery.md)重新核对相关输入和结果。工具完成后回到[主流程](../SKILL.md)对应阶段。

## 5. 获取外部工具包

1. 需要外部工具包时，从 [assets/migration-tools.json](../assets/migration-tools.json) 的 `migration_tools` 读取所选工具的 `name`、`file_name` 和 `download_url`；PHP 内置流程不以该外部工具可用为前提。
2. 获取前核对包名、下载地址和实际制品的版本、平台及语言支持。信息不一致时，查明本次所需版本和来源，再按安装流程处理，不根据文件名猜测包内容。
3. Agent 按 name 读取所需工具，先检查已有包；缺包时将 download_url、实际版本和安装位置纳入[获取与安装方案](component-installation.md)，用户确认后下载、解包、验证并按任务需要使用。材料放入 WORK_DIR/downloads/，工具安装到 WORK_DIR/build/ 下，核对实际版本、架构和语言支持范围后继续迁移。
