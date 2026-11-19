# 阶段 1 待确认项（stage_1_pending_items）

> 本文件由阶段 1 子 agent 写入，供主编排在阶段 3 统一向用户提问。
> 若无待确认项，写入空清单并标注"无待确认项"。

---

## 待确认项格式

每条待确认项为一个 YAML 代码块，`id` 以 `env_` 为前缀：

```yaml
- id: env_<名称>            # env_ 前缀，如 env_go_version
  category: 环境检测
  question: "<具体问题，描述需要用户决策的内容>"
  options:
    - id: <选项id>           # 如 install、skip、abort
      label: "<选项标签>"    # 如 安装项目指定版本、跳过、中止
  context: "<决策依据，描述检测到的现状和影响>"
```

---

## 填写示例

```yaml
- id: env_go_version
  category: 环境检测
  question: "go.mod 声明 Go 1.23.4，已检查的本机 SDK 最高为 Go 1.22.9。是否下载 Go 1.23.4？"
  options:
    - id: install_required
      label: "在工作目录下载并准备 Go 1.23.4"
    - id: provide_path
      label: "提供其他已安装的兼容 Go 路径"
    - id: abort
      label: "中止"
  context: "本机选择器返回 download_required。项目模块声明保留原样，已安装的 SDK 均低于要求。"
```

```yaml
- id: env_cgo_cross_compiler
  category: 环境检测
  question: "项目使用 CGO（import \"C\"），在 x86 交叉编译 arm64 需要 aarch64-linux-gnu-gcc，当前未检测到，如何处理？"
  options:
    - id: install_cross
      label: "安装 aarch64-linux-gnu-gcc 交叉编译器"
    - id: native_compile
      label: "改在 ARM 服务器上原生编译（无需交叉编译器）"
    - id: abort
      label: "中止"
  context: "项目中 src/cgo/xxx.go 使用 import \"C\"；当前环境 uname -m 输出 x86_64；aarch64-linux-gnu-gcc 未安装。CGO 交叉编译需要 C 交叉编译器。"
```

```yaml
- id: env_bazel_version
  category: 环境检测
  question: "Bazel 项目需要 4.0.0，ARM 已安装 5.0.0，如何处理？"
  options:
    - id: install_required
      label: "安装项目指定版本 4.0.0"
    - id: use_installed
      label: "使用已安装版本 5.0.0"
    - id: abort
      label: "中止"
  context: "项目 .bazelversion 指定 4.0.0；arm64 bazel --version 输出 5.0.0。"
```

---

## 实际输出示例（无待确认项）

```yaml
# 无待确认项
# 静态准备条件未见缺口；未执行安装、编译或运行验证
```
