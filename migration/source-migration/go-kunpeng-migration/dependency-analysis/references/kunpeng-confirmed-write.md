# 写入 ARM 确认清单与执行真实切换

> 本文件是「查到分支 → 用户确认 → 切换并校验」闭环的写入端与切换端，描述阶段 3 中的两个连续动作：
> 1. **阶段 3 登记与确认**：用户确认某依赖的 ARM 适配分支后，按**依赖库**将其登记到 `$WORK_DIR/kunpeng_confirmed.md`（仅写清单文件），再就每个待切换依赖**逐项经用户确认**
> 2. **阶段 3 末尾切换**：确认通过后，立即把构建配置里这些依赖的分支 / commit / URL / Go 版本约束替换为清单记录的 ARM 版本，并做基础校验，让项目在进入阶段 4（源码迁移扫描）前就已是 ARM 版本
>
> 切换放在阶段 3 末尾（而非阶段 4）的原因：用户刚确认完、信息最全时顺手切掉，避免拖到阶段 4 与源码适配交织；阶段 4 因此可专注源码迁移扫描与适配。

> **顺序约束**：登记可逆（仅改一个清单文件），必须在用户明确确认后才执行；切换会修改项目源码树，必须在登记后、用户逐项确认切换后立即执行，并在进入阶段 4 前完成校验。

---

## 阶段 3：写入 ARM 确认清单

> **输入来源有两条**，写入方式相同：
> - 阶段 2 命中 `$WORK_DIR/kunpeng_confirmed.md` 的依赖（已知 ARM 适配，无需再问用户）
> - 阶段 3 通过向用户提问让用户**新确认**的依赖（清单里没有、探测后由用户提供 ARM 分支/包路径）

### 步骤 1：定位依赖库区块

先确保可写实例存在（首次使用时从 skill 模板复制；阶段 2 已初始化则跳过）：

```bash
[ -f "$WORK_DIR/kunpeng_confirmed.md" ] || \
  cp "$SKILL_DIR/dependency-analysis/assets/kunpeng_confirmed_template.md" "$WORK_DIR/kunpeng_confirmed.md"
```

打开 `$WORK_DIR/kunpeng_confirmed.md`，按**依赖库名**查找区块。区块标题格式：

```markdown
## <依赖库名>
```

**若已存在**：更新该区块的 ARM 适配记录（一个依赖库只保留一条记录）。

**若不存在**：在文件末尾「已确认依赖记录」下追加一个新区块，使用统一表头：

```markdown
## <依赖库名>

| ARM 适配分支/commit | ARM URL/路径 | 来源项目 | 备注 |
|--------|--------|--------|--------|
```

### 步骤 2：写入一条记录

按依赖类型填写该依赖库唯一的 ARM 适配记录：

| 依赖类型 | ARM 适配分支/commit | ARM URL/路径 |
|---------|--------------------|--------------|
| Go 模块（git 类） | 探测/用户确认的 ARM 分支名 + commit | `—` |
| CGO 依赖的 C 库（git 类） | 探测/用户确认的 ARM 分支名 + commit | `—` |
| CGO 依赖的 C 库（预编译包） | `—` | ARM 版下载地址或库路径 |
| Go 汇编依赖 | `—` | arm64 汇编实现路径或纯 Go 替代说明 |
| 用户提供本地 ARM 包 | `—` | 用户提供的本地路径 |

- **来源项目**：填当前主仓名，便于溯源
- **备注**：特殊操作说明，如「需 CGO_ENABLED=1 CC=aarch64-linux-gnu-gcc」「纯 Go 替代汇编」等；无则填 `—`

### 步骤 3：在 user_decisions.txt 中同步留痕

```
[<时间戳>] <依赖名> → 已确认 ARM 适配，kunpeng_confirmed.md 已登记（ARM 分支：<分支>）
[<时间戳>] <依赖名> → 用户选择「禁用该模块」
[<时间戳>] <依赖名> → 用户提供本地 ARM 包路径：<路径>
```

---

### 步骤 4：确认后切换分支并校验（阶段 3 末尾）

> 登记完成后**立即**在阶段 3 末尾完成切换，不要拖到阶段 4。

#### 待切换清单汇总

| 来源 | 依赖的 ARM 适配信息从哪取 |
|------|------------------------|
| 阶段 2 命中 `$WORK_DIR/kunpeng_confirmed.md` | 清单该依赖库区块记下的 ARM 分支/commit/URL/备注 |
| 阶段 3 新登记 | 刚写入清单的记录 |

#### 切换前必须用户确认（不可跳过）

> **为什么必须确认**：清单记录的 ARM 分支未必与当前项目实际情况一致，一旦切错，编译错误极难定位。因此**任何依赖的分支/commit/URL 切换，都必须先经用户确认，不得自动执行**。

执行任何切换命令前，**必须向用户提问**，逐项让用户拍板：

```
question: "<依赖名> 清单记录的 ARM 适配为 <ARM 分支/commit/路径>，是否切换？"
options:
  - "确认切换到 <ARM 分支/commit/路径>"
  - "我要先核对，暂不切换该依赖"
  - "不切换（保持现状）"
```

确认后，按构建系统执行切换：

#### go mod 项目：replace 指令切换

```bash
cd $PROJECT_ROOT

# 对 Go 模块依赖：在 go.mod 中添加 replace 指令指向 ARM 版本
# 示例：依赖名 = github.com/myorg/private-lib，ARM 分支 = arm64
# 方式一：replace 到本地路径（用户提供的 ARM 版本源码）
#   replace github.com/myorg/private-lib => /path/to/arm64/version
# 方式二：replace 到特定 commit（需先 fetch）
#   replace github.com/myorg/private-lib v1.0.0 => github.com/myorg/private-lib v1.0.1-arm64

go mod tidy  # 整理依赖
```

#### Bazel 项目：WORKSPACE 切换

```bash
cd $PROJECT_ROOT

# 1. 备份原 WORKSPACE
[ -f WORKSPACE ] && [ ! -f WORKSPACE.x86_backup ] && cp WORKSPACE WORKSPACE.x86_backup

# 2. 切到 ARM 版（若项目使用 WORKSPACE_arm）
if [ -f WORKSPACE_arm ]; then
    cp WORKSPACE_arm WORKSPACE
    echo "WORKSPACE 已切换到 ARM 版"
fi

# 3. 把 git 类依赖切到清单记录的 ARM 分支
ARM_BRANCH=<取自清单记录>
DEP_DIR=$(bazel info output_base 2>/dev/null)/external/<依赖名>
if [ -d "$DEP_DIR" ]; then
    git -C "$DEP_DIR" fetch origin "$ARM_BRANCH"
    git -C "$DEP_DIR" checkout "$ARM_BRANCH"
fi
```

#### Make/Blade 项目：更新依赖路径变量

```bash
cd $PROJECT_ROOT

# 更新 Makefile 或 BUILD 文件中的依赖路径指向 ARM 版本
# 示例：Makefile 中
#   CGO_LDFLAGS = -L/path/to/arm64/libs -lxxx
```

---

#### 切换后校验（一句话提醒）

> 切换完别忘了校验：每个依赖是否真切到了清单记录的 ARM 分支/路径。

进入阶段 4 前校验清单：

- [ ] 待切换清单中每个依赖，对应的 ARM 分支/路径/URL 在项目里**确实存在**
- [ ] go mod：`go mod verify` 通过，`go build` 可解析所有依赖
- [ ] Bazel：`WORKSPACE` 当前内容来自 `WORKSPACE_arm`（`diff WORKSPACE WORKSPACE_arm` 应无差异）
- [ ] CGO 依赖的 C 库：`file /path/to/lib*.so` 输出含 `aarch64`
- [ ] 对阶段 3 中用户回复「禁用该模块」的依赖，对应的构建目标已被注释/移除
- [ ] `$WORK_DIR/reports/user_decisions.txt` 与本次切换实际动作一致

校验通过后，阶段 3 结束，进入阶段 4（源码迁移扫描）。

---

## 失败回滚

```bash
# go mod
git -C $PROJECT_ROOT checkout -- go.mod go.sum

# Bazel
[ -f WORKSPACE.x86_backup ] && cp WORKSPACE.x86_backup WORKSPACE

# Make/Blade
git -C $PROJECT_ROOT checkout -- Makefile BUILD
```

回滚后将失败原因记录到 `$WORK_DIR/reports/switch_failures.txt`，再回到阶段 2 重新分析。
