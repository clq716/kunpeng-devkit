# 测试用例编写约定

本文是阶段 4 功能用例设计（`rpm-install-test/rpm-install-test.md` 第 2 节，必做前置步骤）与阶段 5 失败分析（`failure-analysis/failure-analysis.md`）的详细展开，需要在为包新增/修改手写用例时阅读。用例注册表为 `scripts/test_registry.py` 的 `SPECIFIC` 字典（按包名 key）；未登记的包由编排器自动生成通用用例（generic），通用用例只检查「已安装、文件在、命令能找到」，不代表功能可用。

## 编写约定

- 在 `scripts/test_registry.py` 的 `SPECIFIC` 字典中按包名 key 增删手写用例，未列入的包由编排器自动生成通用用例。
- 对 RPM 元数据文件清单中包含 `/usr/bin/`、`/usr/sbin/` 等可执行文件的包，优先结合包摘要、RPM 文件清单及可用的帮助/手册信息，利用 LLM 设计有实际功能断言的测试用例，而不只检查 `command -v`。用例须确认该程序确实由待测包提供；需要查命令参数时可先检查 `--help`/`--version` 等只读信息，再确定安全、可重复的输入。
- 将审核后的 LLM 用例加入 `SPECIFIC`，使用与普通手写用例相同的 schema，由编排器在安装成功后执行。通用用例仍作为未注册包的基础回退；LLM 不可用或无法确认安全用法时，不猜测破坏性命令，保留通用检查并注明局限。
- 每个用例的 `cmd` 必须在**通过时返回 exit 0**：用 `grep -q`/`test -f`/`command -v` 等收敛判定，避免依赖人工判读输出。
- 测试命令必须非交互、可重复且无破坏性副作用；不得删除/覆盖用户数据、修改系统配置或启动长期驻留服务。对网络、root 权限、外部服务有依赖的场景应避免或明确隔离。
- 长运行命令加 `timeout N` 并在 `timeout` 字段填秒数。
- 编译类测试：把源码放进 `scripts/tests/`，在 `assets` 字段列出，编排器自动 SCP 上传到验证目标的 `/tmp/oe_verify_assets/`，命令里引用该路径即可。

## 新增一个包（示例）

```python
{
    "name": "foo",
    "category": "示例类别",
    "description": "foo 工具的用途说明",
    "rpms": ["foo-1.2.3-1.oe2203sp1.aarch64.rpm"],
    "pkg_names": ["foo"],
    "assets": [],
    "tests": [
        {"name": "版本", "cmd": "foo --version 2>&1 | grep -q 'foo'", "timeout": 15},
        {"name": "功能", "cmd": "foo --run-something && test -f /tmp/foo.out", "timeout": 30},
    ],
}
```

用例字段：`name`（报告中显示的用例名）、`cmd`（在验证目标上以 `sh -c` 执行的命令，exit 0 为通过）、`timeout`（秒数，超时记为失败且 `timed_out=true`）。包定义字段说明见下文「相关参考」。

若某包必须与伴随包一起安装才有意义（如 `foo-devel` 需带主包 `foo` 才有头文件与库），在 `test_registry.py` 的 `GROUPS` 中以组主名为 key 定义成员列表：遍历时组主名命中则整组安装/测试，其余成员名标记「已被组覆盖」并跳过。

## 相关参考

- 目标定义字段（`name`/`rpms`/`pkg_names`/`assets` 等）、测试用例命令模板、LLM 设计功能用例的流程、编译类测试细节：[package-verify-guide.md](package-verify-guide.md) 的「目标定义字段」「测试用例命令配方」「编译类测试」章节。
- 哪些包会被跳过、核心类库低版本依赖如何处理：[core-lib-skip-rules.md](core-lib-skip-rules.md)。
