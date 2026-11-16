# 迁移源码副本与交付

阶段 1/2 从 `ORIGINAL_PROJECT_ROOT` 读取项目输入。首次阶段 3 确认后，在依赖切换或任何项目写入前，由主编排建立两份副本。

| 路径 | 用途 |
|---|---|
| `ORIGINAL_PROJECT_ROOT` | 用户提供的项目源码。读取实际源码和原提交信息。 |
| `BASELINE_ROOT` | 工作目录内的原版快照，保存迁移前实际使用的源码、构建配置及依赖布局。 |
| `PROJECT_ROOT` | 同一快照派生的可写副本，承接依赖切换、扫描与适配、构建和修复。 |
| `WORK_DIR` | 源码副本、可写依赖、验证临时目录和报告的根目录，位于原项目外。 |

创建副本前核对各目录的实际路径，保证工作目录与原项目分离。记录原提交（如适用）、已有未提交改动及所用快照标识。以用户当前有效的源码为输入，保留相关未跟踪文件、vendor 和已获取的子模块源码。按原构建目标保留必要隐藏文件、目录结构和执行权限。已知纯构建缓存可排除，记录排除范围。

以下是源码可直接复制的项目的示例。使用本次独立的空目录，恢复任务时复用已记录的副本路径与基线提交。保留独立的文件内容和 Git 元数据，避免硬链接工作副本或在原仓库注册工作树。

```bash
mkdir -p -- "$WORK_DIR/sources"
SOURCE_RUN_DIR=$(mktemp -d -- "$WORK_DIR/sources/run.XXXXXX")
BASELINE_ROOT="$SOURCE_RUN_DIR/baseline"
PROJECT_ROOT="$SOURCE_RUN_DIR/candidate"
mkdir -- "$BASELINE_ROOT" "$PROJECT_ROOT"
rsync -a --exclude='.git' -- "$ORIGINAL_PROJECT_ROOT/" "$BASELINE_ROOT/"
rsync -a -- "$BASELINE_ROOT/" "$PROJECT_ROOT/"
```

为候选副本建立独立 Git 仓库，将本次纳入迁移的输入建立为初始提交，记录其完整 ID 为 `MIGRATION_BASE_REV`。这个提交代表快照内容，包括本次使用的现有未提交修改。后续 patch 以它为差异起点。若项目需要原 Git 历史、标签或子模块元数据，可在工作目录内独立克隆并还原实际输入，再建立差异基线。创建和调用候选仓库时使用其本地 Git 上下文，清除指向原仓库的 `GIT_DIR`、`GIT_WORK_TREE`、`GIT_INDEX_FILE` 等环境覆盖。

在运行会写文件的命令前核对其工作目录和真实写目标。检查符号链接、`go.work use`、`replace`、继承的 `GOWORK` 与 `GOFLAGS=-modfile`、子模块、构建脚本的绝对路径、容器挂载和编译输出是否可能写回原项目或原版快照。将需写入的依赖复制到 `WORK_DIR` 并让构建使用该副本。构建工具缓存及重定向产物使用 `WORK_DIR`。需要原样保留的链接或依赖布局从快照派生临时构建副本后再调整路径，记录任何影响构建或测量的差异。

将原项目、原版快照、新版副本路径、快照标识及 `MIGRATION_BASE_REV` 写入 `$WORK_DIR/reports/source_changes.txt`，交给后续阶段与委托任务。阶段 5 可能写文件的原版构建及临时基准用例使用工作目录内派生的测量副本。阶段 6 交付新版副本、相对快照的 patch 和报告，供用户检查与应用。
