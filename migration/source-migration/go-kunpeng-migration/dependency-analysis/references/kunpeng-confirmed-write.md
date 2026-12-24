# 免检清单登记与依赖切换

> 仅当 `stage_2_switch_list.md` 存在命中项，或用户确认了新的依赖 ARM 适配信息时读取。
> 所有切换只在 `PROJECT_ROOT` 副本内执行，`SOURCE_ROOT` 全程只读。

## 1. 登记到免检清单

`$WORK_DIR/kunpeng_confirmed.md` 按依赖库名索引，每个依赖一个 `## <依赖库名>` 区块加一条记录（字段与可选列见[模板](../assets/kunpeng_confirmed_template.md)）：

```markdown
## example.org/priv

| ARM 适配分支/commit | ARM URL/路径 | 来源项目 | 备注 |
|--------|--------|--------|--------|
| arm64 @ abc123 | — | 本项目 | 私有 Go 模块仓，arm64 分支已含适配 |
```

- 已有区块时更新原记录，不新增重复区块；git 类填 ARM 分支或 commit，预编译包填 ARM 路径或下载地址，无该字段填 `—`；备注写特殊要求（如 `CGO_ENABLED=1`、指定 `CC`）。
- 分层加载：任务级 `$WORK_DIR/kunpeng_confirmed.md` > 机器级（登记表 `confirmed_deps` 指向的文件，未登记时取 `/opt/kunpeng-migration/kunpeng_confirmed.md`）> Skill 内置基线 `assets/kunpeng_confirmed_builtin.md`（缺失则该层为空）。按依赖名去重，同名以先命中的一层为准，`stage_2_switch_list.md` 标注来源层。

## 2. 逐项确认后切换

对 `stage_2_switch_list.md` 的每一行先向用户确认，得到明确答复后再执行。

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" switch \
  --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
  --action plan --dep <依赖名> \
  --kind replace|branch|url|path|remove|skip \
  --target <ARM 分支/commit/URL/路径> \
  --files <受影响的项目相对路径...>
```

`--action plan` 把受影响文件备份到 `reports/switch_backup/<依赖名>/`，并把该依赖记入 `migration_state.json` 的 `switch_items`。子模块切换把受影响的子目录 `go.mod`/`go.sum` 一并写进 `--files`（如 `submod/go.mod submod/go.sum`），`--action verify` 逐个核对，缺失时按子模块路径报错。

按构建系统执行实际切换（由模型在副本内执行，脚本只负责备份、留痕与校验）：

| 构建系统 | 切换动作 |
| :--- | :--- |
| go mod | 在 `go.mod` 增改 `replace`，必要时先 `eval "$(python3 -B "$SKILL_DIR/scripts/go_verify_gate.py" go-env --work-dir "$WORK_DIR" --format shell)"` 注入代理、缓存与项目 Go 再 `go mod tidy` |
| Bazel | 切换 `WORKSPACE` / `MODULE.bazel` 中的依赖 URL 或 commit |
| Make / Blade | 改 `CGO_LDFLAGS`、依赖路径变量或 `go_repository` 声明 |
| 预编译 C 库 | 替换为 arm64 产物，或改为从源码编译 |

执行完成后登记结果：

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" switch \
  --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
  --action record --dep <依赖名> --result applied --note "<实际改动摘要>"
```

## 3. 校验

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" switch \
  --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
  --action verify --dep <依赖名>
```

`--action verify` 逐项核对并把结果写回 `switch_items`：

- 记录过的受影响文件仍然存在；
- `--kind path` 的目标路径存在；`--kind replace` 只在目标是本地路径形态（以 `.` 或 `/` 开头）时查盘，远端 `module@version` 目标不查盘；登记的每个 `go.mod` 都引用了该目标；目标是本地路径时 `switch_items` 记 `portable_warning: true`，`gate` 告警且交付报告写明补丁不可跨机复用，优先改用远端 `module@version`；
- 受影响的 `.so` / `.a` 经 `file` 识别为 `aarch64`；
- `--kind skip` 直接记为已验证；`--kind branch|url|remove` 只核对受影响文件，切换是否生效以阶段 4 入口 `go_verify_gate.py baseline --phase probe` 的基线构建为准。

全部通过时状态为 `verified`；`state_manager.py gate` 要求每个切换项都是 `verified`。

## 4. 版本升级

阶段 2 记录了候选版本的依赖用 `--kind version --target <版本> --files go.mod go.sum`：在副本内改 `require`，`eval "$(python3 -B "$SKILL_DIR/scripts/go_verify_gate.py" go-env --work-dir "$WORK_DIR" --format shell)"` 注入代理、缓存与项目 Go 后 `go mod tidy`，再 `--action record` 与 `--action verify`；后者校验每个 `go.mod` 的 `require` 与同目录 `go.sum` 条目都指向该版本。

默认逐项向用户确认后执行。仅当新版本与锁定版本同主版本、且只在目标架构路径新增实现（源架构路径的构建标签与导出符号未变）时可自动升级，并在阶段 4 入口 `go_verify_gate.py baseline --phase probe` 的基线构建中验证、在交付说明中告知；基线构建失败或任一条件不满足时用 `--action rollback` 回滚并回到确认流程。

## 5. 失败回滚

校验失败时脚本把原因追加到 `reports/switch_failures.txt`，并把该项标记为 `failed`。此时：

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" switch \
  --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
  --action rollback --dep <依赖名>
```

回滚只恢复本次备份覆盖的文件，保留此前已成功的切换项。回滚后回到阶段 2 重新分析该依赖，或在阶段 3 重新向用户确认处置方式。

## 6. 禁止动作

- 未取得用户逐项确认不得执行任何切换命令，不得在 `SOURCE_ROOT` 内执行切换。
- 不得用 `--kind skip` 掩盖未完成的切换；确实不需要切换时须在 `--action plan` 或 `--action record` 的 `--note` 写明理由。
