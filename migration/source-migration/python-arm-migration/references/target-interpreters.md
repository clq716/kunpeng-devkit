# 目标解释器与依赖工具

## 1. 工具与目标分离

工具使用 Python 3.11+ 和 requirements-tooling.txt。通过 MIGRATION_TOOL_PYTHON 选择工具，--target-python 选择同机的 64 位 CPython 2.7 或 3.6+。探针、AST 和 compile 使用清理过的环境、独立空目录和标准库；不执行项目源码。

目标 Python 3 的普通 pip/venv 命令使用 `target_flags=(-I)`；2.7 使用 `target_flags=(-E -s)`。该 Bash 数组根据 env-scan 的 python.version_info 设置，并记在 progress.md。不要将探针的 -S 用于安装环境：它会改变 site/venv 行为。工具程序不需要也不能降级到 Python 2。

## 2. 创建目标环境

Python 3 具备 venv 时：`"$target_python" -I -m venv "$WORK_DIR/build/venv"`。缺 pip/venv 按组件获取流程补齐，不切换系统默认解释器。Python 3.6/3.7 使用兼容其版本的 pip；先查本次 pip 的 install --help，只有同时支持 --dry-run 和 --report 才用现代解析示例，否则走第 3 节。

Python 2.7 没有标准库 venv。先在任务 build/legacy-tooling 下用独立工具 Python 3.11 创建环境，从获准来源安装预编译 virtualenv==20.21.1 及其兼容依赖；保留来源与哈希。随后运行：

```bash
"$WORK_DIR/build/legacy-tooling/bin/python" -I -m virtualenv \
  --python "$target_python" --no-download --no-periodic-update \
  --pip 20.3.4 --setuptools 44.1.1 --wheel 0.37.1 "$WORK_DIR/build/venv"
pip_python="$WORK_DIR/build/venv/bin/python"
target_flags=(-E -s)
"$pip_python" "${target_flags[@]}" -m pip --isolated --version
```

确认实际目标版本/路径和安装的引导包版本。virtualenv 在 20.22 起移除 Python 2/3.6 目标创建支持，不能直接用最新版替代；pip 20.3.4 是 2.7 分支，不能为使用新参数而升级到不支持目标的版本。依据：[virtualenv](https://virtualenv.pypa.io/en/latest/changelog.html#v20-22-0-2023-04-19)、[pip](https://pip.pypa.io/en/latest/development/release-process/)。

## 3. 旧版 pip 的离线试装

全部候选先经过 inspect-wheels，声明/闭包和来源已核对，再使用同一目标解释器创建另一个全新 trial-venv。只在该试装环境运行离线 install（--no-index --find-links 已检查目录 --only-binary=:all: -r 已审阅入口），保存命令/退出码/日志；不要传 --dry-run 或 --report。

试装后保存 `pip list --format=json`、`pip check` 和已安装 .dist-info 元数据清单。Agent 对照入口、约束、extras、目标 marker 和传递 Requires-Dist 核对实际集合，不能仅凭 install 退出 0 或 pip check 断言完整图。若试装环境的安装集合与确认图一致、无失败残留/无关构建工具且验证通过，可原地作为最终运行环境，记录实际路径，不移动/复制/改名。只有污染、不可解释残留或目标 ABI 变化时才新建；如另建正式环境，沿用同一确认图。分别保存实际证据，不伪造 pip 原生 report。

源码构建使用独立 build-venv，安装已审阅的构建工具；项目后端要求不同兼容版本时按实际方案记录，不无条件套用最新工具。目标 2.7 的迁移不自动转换为 Python 3，也不代表运行行为已验证。
