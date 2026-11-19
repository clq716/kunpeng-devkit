# 写入 ARM 确认清单与执行真实切换

> 本文件规定依赖适配记录、分支 / commit / URL 切换及校验。遵循主控的[无人值守执行规则](../../SKILL.md#35-无人值守执行)：所有用户确认只在阶段 3；后续阶段不提问、不返回阶段 3 等待确认。
> - **已知切换**：阶段 3 汇总候选、适用条件及后续自动选择委托，复用本会话已有明确决定；记录后在阶段 3 末尾完成切换及基础校验。
> - **新发现切换**：阶段 4/5 依据真实委托自行选择最合适的兼容方案，先记录自动决策再执行。没有逐项确认记录不等于没有授权；不得仅因此保留不兼容依赖或停止迁移。

> **执行边界**：授权来源可以是用户对具体选项的明确决定，或阶段 3 统一迁移确认中明确包含的后续自动选择委托，或本会话已经给出的同等明确委托。历史 ARM 清单、含糊的“同意迁移”不能替代真实授权；显式拒绝、项目 Go 版本、amd64 兼容、功能契约及实际执行权限仍优先约束选择。切换只写入[工作目录内的新版副本](../../references/migration-workspace.md)，保留原版及用户已有修改。阶段 4 新发现的切换仍须先完成适用的 DevKit 扫描再修改；涉及新源码时补齐其扫描覆盖。

---

## 写入 ARM 适配清单

> **输入来源**：阶段 2 命中的历史适配记录、阶段 3 汇总处理的候选，以及后续阶段在真实委托内自动选定的候选。历史记录只提供线索，仍须核对当前项目适用条件；自动选择不标成用户逐项确认。阶段 2 本身只输出待切换清单，不执行下述切换。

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
| Go 模块（git 类） | 静态核对后选定的 ARM 分支名 + commit | `—` |
| CGO 依赖的 C 库（git 类） | 静态核对后选定的 ARM 分支名 + commit | `—` |
| CGO 依赖的 C 库（预编译包） | `—` | ARM 版下载地址或库路径 |
| Go 汇编依赖 | `—` | arm64 汇编实现路径或纯 Go 替代说明 |
| 用户提供本地 ARM 包 | `—` | 用户提供的本地路径 |

- **来源项目**：填当前主仓名，便于溯源
- **备注**：记录适用条件、验证状态和关联 `decision_id`；可补充「需 CGO_ENABLED=1 CC=aarch64-linux-gnu-gcc」等操作说明。未验证候选不能写成验证通过。

### 阶段三归并依赖决定

阶段 3.1 将本次会话中真实存在的决定整理到已有 `reports/user_decisions.txt`。有依赖决定时用 `dependency-decisions` 围栏内的 JSON 数组表示，保留原话或对应消息位置作为 `evidence`。每项包含 `decision_id`、`source: "user"`、`action: "dependency_change"`、`scope`（精确依赖名）、`selected_option` 和 `evidence`。可按明确范围限制 `route` 或 `switch_id`。只有覆盖全部依赖的真实委托或拒绝才填写 `scope: "*"`。有其他条件时，仅将已满足条件的具体切换写入其 `switch_id` 范围，并保留核对依据。

`stage3_questions.py` 给同一依赖、当前/目标引用、操作和路线生成稳定的切换 ID。首次整理清单即可取得 ID，再归并已有决定后发出剩余问题。阶段 1/2 若已登记同一问题，用同一 ID 或在 `decision.switch_id` 指向它。直接选定特定候选填 `switch` 和对应 `switch_id`；委托按条件选择填 `delegate`；保留原引用或明确拒绝填 `keep`。拒绝优先于通用委托。历史迁移记录、技术可行性和代理推测均不提供本次权限。旧文本中已有真实授权时先按原范围归并，再运行提问入口。

### 步骤 3：在 user_decisions.txt 中同步留痕

执行切换前，在 `$WORK_DIR/reports/user_decisions.txt` 写入问题、候选选项、所选方案、理由及证据、真实决策来源和执行状态。自动决定使用 `source=agent_auto`，关联真实委托，不能记录为用户逐项同意：

```text
decision_id: dep_<依赖名>_<序号>
stage: <3/4/5>
question: <为何需要调整当前分支/commit/URL>
options: <保持原引用、兼容候选及其适用条件>
selected_option: <选项ID及固定分支/commit/URL或其他方案>
reason_and_evidence: <Go/amd64/功能兼容性、性能依据及文件位置>
source: <user/agent_auto>
authority: <真实用户决定或统一委托的记录ID与覆盖范围>
execution_result: 待执行
validation_result: 待验证
```

执行及校验后更新结果，失败时记录回滚或替代选择。实际依赖改动在 `source_changes.txt` / `fix_history.txt` 中关联同一 `decision_id`，清单记录不能代替决策与验证证据。

---

### 步骤 4：按决策切换并校验

> 已知切换登记后在阶段 3 末尾完成；阶段 4/5 新发现的兼容调整按上述委托、记录和扫描门控执行，不重新弹出确认窗口。

#### 待切换清单汇总

| 来源 | 依赖的 ARM 适配信息从哪取 |
|------|------------------------|
| 阶段 2 命中 `$WORK_DIR/kunpeng_confirmed.md` | 清单该依赖库区块记下的 ARM 分支/commit/URL/备注 |
| 阶段 3 新登记 | 刚写入清单的记录 |
| 阶段 4/5 新发现 | 委托范围内自动选定并关联 `decision_id` 的候选及证据 |

#### 切换前核对决定及适用条件

阶段 3 将已知依赖的保持现状、切换兼容版本或其他方案集中呈现，不要求在每个命令前重复询问。阶段 4/5 新发现的分支 / commit / URL 调整，先核对真实委托及显式拒绝，再比较候选并自动选择；范围内缺少单项记录时补记自动决策即可，不能因此判为未授权。

切换前静态核对候选依赖的 Go 要求、amd64 支持和功能契约。历史 ARM 记录及通用委托均不允许升级 / 降级项目 Go、丢弃 amd64 或放宽功能契约；保持这些约束后优先选择有证据支持的高性能实现。禁用模块不能作为默认兼容修复，只能遵循用户对功能范围的明确决定。确有显式拒绝、委托范围外操作或实际权限不可用时，选择可执行且保持契约的方案；无可行方案则记录未完成并继续其他工作，不在后续阶段请求确认。

保存本次切换前的相关文件副本，保留用户已有修改。执行前按[工作目录约定](../../references/migration-workspace.md)核对新版副本和外部依赖的实际写入位置。本地依赖路径只从授权来源取源，验证专用映射只在工作目录内的验证副本使用。后续校验和整理均使用 `PROJECT_GO`，依赖固定到核对后的版本 / commit，不使用浮动最新版本。

#### go mod 项目：replace 指令切换

```bash
cd -- "${PROJECT_ROOT:?}" || exit 1

# 对 Go 模块依赖：在 go.mod 中添加 replace 指令指向 ARM 版本
# 示例：依赖名 = github.com/myorg/private-lib，ARM 分支 = arm64
# 方式一：仅在临时验证副本中 replace 到 WORK_DIR 内的依赖副本
#   replace github.com/myorg/private-lib => <工作目录内的 ARM 依赖副本>
# 方式二：replace 到特定 commit（需先 fetch）
#   replace github.com/myorg/private-lib v1.0.0 => github.com/myorg/private-lib v1.0.1-arm64

# 确有依赖整理需要时，使用项目已锁定工具链
GOTOOLCHAIN=local "$PROJECT_GO" mod tidy
# 检查 go.mod/go.sum 差异：Go 版本保持不变，依赖调整须与已记录的决定及委托范围一致
```

#### Bazel 项目：WORKSPACE 切换

```bash
cd -- "${PROJECT_ROOT:?}" || exit 1

# 1. 切到 ARM 版（若项目使用 WORKSPACE_arm）
if [ -f WORKSPACE_arm ]; then
    cp WORKSPACE_arm WORKSPACE
    echo "WORKSPACE 已切换到 ARM 版"
fi

# 2. 将依赖声明更新为清单确认的 remote、commit 或分支
# 使用本任务在 WORK_DIR 下的 Bazel output_base 校验依赖解析
```

#### Make/Blade 项目：更新依赖路径变量

```bash
cd -- "${PROJECT_ROOT:?}" || exit 1

# 更新 Makefile 或 BUILD 文件中的依赖路径指向 ARM 版本
# 示例：Makefile 中
#   CGO_LDFLAGS = -L/path/to/arm64/libs -lxxx
```

---

#### 切换后校验

> 切换完别忘了校验：每个依赖是否真切到了清单记录的 ARM 分支/路径。

阶段 3 已知切换在进入阶段 4 前完成以下基础校验；阶段 4/5 新切换也执行这些校验，并在阶段 5 补齐受影响的构建、功能及性能验证：

- [ ] 待切换清单中每个依赖，对应的 ARM 分支/路径/URL 在项目里**确实存在**
- [ ] go mod：已核对 require/replace 的目标与 Go 版本要求；适用时使用锁定工具链执行 `go mod verify`。阶段 3 不为校验执行项目构建，编译留阶段 5
- [ ] 项目 Go 版本/发行方、`go`/`toolchain` 声明保持不变，依赖和构建工具没有隐式切换 SDK；amd64 兼容及功能契约未被改变
- [ ] Bazel：实际采用的依赖 remote/commit 与决定一致；采用 `WORKSPACE_arm` 时核对复制后的差异，不覆盖锁定 Go SDK 和 amd64 支持
- [ ] CGO 依赖的 C 库：`file /path/to/lib*.so` 输出含 `aarch64`
- [ ] 对阶段 3 中用户回复「禁用该模块」的依赖，对应的构建目标已被注释/移除
- [ ] `$WORK_DIR/reports/user_decisions.txt` 已更新本次执行和校验结果，实际变更在 `source_changes.txt` / `fix_history.txt` 中关联 `decision_id`

校验通过后，阶段 3 进入阶段 4；阶段 4/5 的新切换继续当前迁移与验证流程，不返回确认窗口。

---

## 失败回滚

只恢复本次切换前保存的相关文件/变更，先核对没有后续修改；不能用 `git checkout --` 把用户原有未提交改动一并抹掉。存在冲突则保留记录。仍在阶段 3 时可汇总处理；阶段 4/5 按[无人值守规则](../../SKILL.md#35-无人值守执行)继续。不能通过回滚、重新整理依赖或替换构建 SDK 改变项目 Go 版本。

回滚后将失败原因记录到 `$WORK_DIR/reports/switch_failures.txt`，并更新关联决策的执行结果。阶段 3 内集中处理用户决策；阶段 4/5 在真实委托内自动选择其他兼容方案并记录选择，仍无法执行时报告具体缺口，继续其他工作。
