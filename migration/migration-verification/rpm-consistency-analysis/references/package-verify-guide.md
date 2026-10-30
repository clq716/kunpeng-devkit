# rpm-consistency-analysis 详细参考

本文补充 `SKILL.md` 中不展开的操作细节：本机 QEMU 管理、目标与用例字段、测试命令配方及验证注意事项。验证模式、配置项、环境变量、执行流程、报告产物和常见排错请以 `SKILL.md` 为准。

## 本机 QEMU 虚拟机管理

仅 `local_vm` 模式需要启动本机虚拟机。镜像、固件、内存、vCPU、端口、日志及 monitor 等参数均从 `assets/vm_config.yaml` 的 `vm` 段读取；启动与生命周期由 `scripts/vm_ctl.py` 管理：

```bash
cd scripts
python3 vm_ctl.py start --wait          # 启动并等待 SSH 就绪
python3 vm_ctl.py status                # 查看 VM 状态及 SSH 端口
python3 vm_ctl.py stop                  # 优雅关机；可用 --force 强制退出
python3 vm_ctl.py restart               # 重启
python3 vm_ctl.py wait-ssh              # 单独等待 SSH 就绪
python3 vm_ctl.py monitor "info status" # 执行 QEMU HMP 命令
```

镜像应为可启动的 qcow2（含 GPT/EFI 引导）。TCG 软模拟启动可能需要数分钟；具体等待时间取决于宿主机和镜像。不要依赖某台机器的绝对路径或固定 QEMU 参数，实际配置以 `vm_config.yaml` 为准。

## 目标定义字段

目标定义由 `scripts/test_registry.py` 中的注册表或编排器生成，常用字段如下：

| 字段 | 说明 |
|---|---|
| `name` | 包标识，用于选择目标和报告命名 |
| `category` / `description` | 可选的类别与用途说明，显示在报告中 |
| `rpms` | RPM 文件名列表（仓库模式下相对源仓库 URL） |
| `local_files` | 本地目录模式下 RPM 在验证目标上的绝对路径；与 `rpms` 对应，提供后跳过远端下载 |
| `pkg_names` | 安装后检查的包名；缺省使用 `[name]` |
| `assets` | 需上传的测试资源文件名，文件放在 `scripts/tests/` 下 |
| `tests` | 测试用例列表 |

测试用例字段：

| 字段 | 说明 |
|---|---|
| `name` | 用例名，显示在报告中 |
| `cmd` | 在验证目标执行的 shell 命令；退出码为 0 才通过 |
| `timeout` | 超时秒数；超时用例记为失败 |

## 测试用例命令配方

用例命令应自行判断成功或失败，不要依赖人工阅读输出。常用模式如下：

| 场景 | 命令示例 |
|---|---|
| 版本或帮助输出包含关键字 | `foo --version 2>&1 | grep -q 'foo'`；`foo --help 2>&1 | grep -q 'Usage'` |
| 文件或库存在 | `test -f /usr/include/foo/foo.h`；`test -f /usr/lib64/libfoo.so` |
| 命令在 PATH 中 | `command -v foo >/dev/null` |
| 多个命令都存在 | `for c in a b c; do command -v "$c" >/dev/null || exit 1; done` |
| 编译并链接 | `g++ -o /tmp/foo /tmp/oe_verify_assets/foo.cpp -lfoo` |
| 输出整行匹配 | `/tmp/foo --x=y 2>&1 | grep -qx y` |
| 输出包含已知摘要 | `/tmp/hash 2>&1 | grep -q '<expected-hash>'` |
| 长时间运行命令 | `timeout N sh -c '<command>'` |

`grep -q` 在匹配时返回 0，未匹配时返回非零，适合直接作为用例判定。使用管道时应确保最终命令能反映测试实际结果，避免前序命令失败却被后序命令掩盖。

### LLM 辅助设计二进制功能用例

当 RPM 安装后包含命令行二进制时，可基于 RPM 的 `files` 清单、包摘要和程序只读帮助信息，使用 LLM 为其设计比“命令存在”更有意义的功能用例：

1. 从安装包文件清单选出该包实际提供的可执行文件；结合包摘要、`--help`、`--version` 或 man 页面确认真实用途和参数，不臆测接口。
2. 选择非交互、可重复、无需网络或外部服务的最小输入，构造能验证功能输出或结果文件的断言。
3. 把用例表达为 `name`、`cmd`、`timeout`，确保成功时返回 0、失败时返回非零，并在 `scripts/test_registry.py` 的 `SPECIFIC` 中人工审核后登记。
4. 对文件转换等场景，使用专属临时路径；测试结束后只清理自身创建的临时文件。不得覆盖用户数据、修改系统配置、删除系统文件、启动常驻服务或执行不可信输入。
5. 如果无法确认安全用法或断言，退回通用的安装/二进制存在检查，并在测试设计说明中标注覆盖有限；LLM 提案需要验证目标上实际运行后才能作为正式用例。

LLM 负责提出测试思路和命令草案，不直接把未经审核的命令执行在验证目标上。仓库中未注册到 `SPECIFIC` 的包仍由编排器生成通用用例，不会在运行时自动调用 LLM。

## 编译类测试

- 将源码放入 `scripts/tests/`，在目标定义的 `assets` 中列出文件名。
- 编排器会将资源上传至验证目标的 `/tmp/oe_verify_assets/`，用例命令引用该路径。
- 例如：`g++ -o /tmp/foo_test /tmp/oe_verify_assets/foo_test.cpp -lfoo -lpthread`。
- 编译用例需确认验证目标具备相应编译工具和开发包；链接失败时检查库顺序、`-l` 参数及对应 `-devel` 包。报告输出摘要可辅助定位 `undefined reference` 等错误。

## 安装与结果判定注意事项

- 使用 `dnf install -y <本地rpm文件>`，由目标 OS 仓库解析依赖；不要用 `rpm -ivh --nodeps` 绕过依赖检查，否则包可能安装后仍无法运行。
- 安装结果应以精确 NEVRA（`name-version-release.arch`）查询确认，而不能只按包名查询。目标系统可能预装同名但版本不同的包，按包名判断会产生误报。
- 成功安装的包按技能设计保留在验证目标上，以便后续包验证时复用依赖；不要自行清理或卸载，除非确有隔离环境需求。
- 本地目录模式在本机提取 RPM 元数据并上传 RPM；仓库模式由验证目标下载 RPM。两种模式的依赖安装和用例判定规则相同。
