# 依赖 ARM 适配免检清单

> 作用：按依赖库索引的跨项目复用知识库，记录其在 ARM (aarch64) 上验证可用的适配分支、commit 或路径；迁移新项目时按依赖库名匹配后，在阶段 3 经用户确认即可直接切换。
>
> 结构约定：每个依赖库占一个 `## <依赖库名>` 区块和一条 ARM 适配记录。已确认过的依赖直接复用，不重复登记，也不记录 x86 版本或全局编译配置。

字段说明：
- ARM 适配分支/commit：git 类依赖切换到的 ARM 分支或 commit；预编译包填 `—`
- ARM URL/路径：预编译包的 ARM 下载地址或库路径；git 类仅在 URL 与原仓不同时填写，否则填 `—`
- 来源项目：该条记录由哪个主仓迁移时确认，便于溯源
- 备注：特殊操作（如「需 CGO_ENABLED=1」「需指定 CC」），无则填 `—`
- 切换方式（可选第 5 列）：`version` / `replace` / `path`，缺省留空
- 触发场景（可选第 6 列）：`blocked-only` / `perf-upgrade` / `all`，缺省留空；`blocked-only` 的依赖在只读探测已判 `arm64-supported` 时不进待切换清单

共享范围：默认是任务级 `$WORK_DIR/kunpeng_confirmed.md`。跨任务复用时把清单放到 `/opt/kunpeng-migration/kunpeng_confirmed.md`，或用 `scripts/tool_registry.py register --key confirmed_deps --path <文件>` 登记。加载顺序为任务级 > 机器级 > Skill 内置基线（`kunpeng_confirmed_builtin.md`，缺失则该层为空），同名依赖以先命中的一层为准，待切换清单标注来源层。

## 已确认依赖记录

> 新依赖确认 ARM 适配后，在文件末尾追加 `## <依赖库名>` 区块；依赖库已存在则更新其记录，不新增重复区块。

### 示例

```markdown
## internal-go-sdk

| ARM 适配分支/commit | ARM URL/路径 | 来源项目 | 备注 |
|--------|--------|--------|--------|
| arm64 @ abc123 | — | 项目A | 私有 Go 模块仓，arm64 分支已含 ARM 适配，无 CGO 依赖 |
```

```markdown
## cgo-libxxx

| ARM 适配分支/commit | ARM URL/路径 | 来源项目 | 备注 |
|--------|--------|--------|--------|
| — | /usr/local/lib/libxxx_arm64.so | 项目B | CGO 依赖的 C 库，从源码编译 arm64 版本安装至系统目录 |
```

```markdown
## example.org/priv

| ARM 适配分支/commit | ARM URL/路径 | 来源项目 | 备注 | 切换方式 | 触发场景 |
|--------|--------|--------|--------|--------|--------|
| arm64 @ abc123 | — | 项目A | 私有 Go 模块仓，arm64 分支已含适配 | replace | blocked-only |
```
