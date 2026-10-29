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
  question: "项目 go.mod 声明 go 1.21，鲲鹏环境已安装 go 1.19.10，如何处理？"
  options:
    - id: install_required
      label: "安装项目指定版本 Go 1.21"
    - id: use_installed
      label: "使用已安装版本 Go 1.19（可能存在兼容性问题）"
    - id: abort
      label: "中止"
  context: "项目 go.mod 中 go 指令声明 go 1.21；鲲鹏环境 go version 输出 go1.19.10 linux/arm64。Go 1.21 引入的新特性（如 min/max 内置函数）在 1.19 上不可用。"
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
# 所有依赖已就绪或已在本阶段自动处理完成
```
