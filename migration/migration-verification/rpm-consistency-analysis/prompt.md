# rpm-consistency-analysis Prompt 模板

常见使用场景的 prompt 模板, 直接复制并替换 `<...>` 占位符即可使用。

---

## 模板 1: 远端服务器验证 (默认模式, 最常用)

```
使用 rpm-consistency-analysis 技能, 通过 SSH 连接到远端 openEuler 服务器验证以下 RPM 包能否在目标 OS 上正确安装并功能可用:

- 远端服务器: <IP 地址>
- SSH 端口: <22>
- 用户名: <root>
- 密码: <密码>
- 源 OS: <openEuler 22.03 LTS SP4>
- 源 RPM 仓库 URL: <如 https://repo.openeuler.com/openEuler-22.03-LTS-SP4/everything/aarch64/Packages/>
- 目标 OS: <openEuler 24.03 LTS>
- 待验证包: <包名1, 包名2, ...>  (留空则验证全部)

请生成 Markdown 验证报告。

【执行要求】按 SKILL.md 的六阶段流程执行: 环境检测与准备 → 包清单获取与依赖分析 → 汇总待确认项并等我确认 → RPM 安装与功能测试 → 失败分析与用例补充循环 → 验证总结报告。需要我决策的事项在阶段 3 一次性提问。
```

## 模板 2: 本机 QEMU 虚拟机验证

```
使用 rpm-consistency-analysis 技能, 在本机 QEMU 虚拟机上验证 RPM 包兼容性:

- 源 OS: <openEuler 22.03 LTS SP4>
- 源 RPM 仓库 URL: <如 https://repo.openeuler.com/openEuler-22.03-LTS-SP4/everything/aarch64/Packages/>
- 目标 OS: <openEuler 24.03 LTS>
- 待验证包: <包名1, 包名2, ...>

请先启动虚拟机, 再执行验证并生成报告。

【执行要求】按 SKILL.md 的六阶段流程执行 (同模板 1), 验证目标为本机 VM。
```

## 模板 3: 全量批量验证 (仓库所有包)

```
使用 rpm-consistency-analysis 技能, 对源 OS 仓库中的全部 RPM 包执行跨版本兼容性全量验证:

- 远端服务器: <IP 地址>
- SSH 端口: <22>
- 用户名: <root>
- 密码: <密码>
- 源 OS: <openEuler 22.03 LTS SP4>
- 源 RPM 仓库 URL: <如 https://repo.openeuler.com/openEuler-22.03-LTS-SP4/everything/aarch64/Packages/>
- 目标 OS: <openEuler 24.03 LTS>

先抓取仓库包列表, 再逐包验证, 最后生成汇总报告。

【执行要求】按 SKILL.md 的六阶段流程执行 (同模板 1); 包数量较多时在阶段 3 与我确认是否分批。
```

## 模板 4: 本地 RPM 目录验证 (上传本地 *.rpm 到 VM 或远端服务器)

```
使用 rpm-consistency-analysis 技能, 验证本地 RPM 目录中的安装包能否在目标 OS 上正确安装并功能可用:

- 本地 RPM 目录: <如 /tmp/local/rpms>  (含若干 *.rpm, 也可用 OE_LOCAL_DIR 指定)
- 验证目标: <远端服务器 IP 或本机 QEMU VM>
- SSH 端口: <22 / 10023>
- 用户名: <root>
- 密码: <密码>
- 目标 OS: <openEuler 24.03 LTS>

把本地目录中的 RPM 包全部上传到验证目标逐一安装测试, 生成 Markdown 验证报告。

【执行要求】按 SKILL.md 的六阶段流程执行 (同模板 1), 使用本地目录模式 (verify.py local)。
```

说明: 本地目录模式 (`verify.py local`) 把本机 `*.rpm` 直接 SCP 上传到验证目标后安装测试,
无需联网抓取仓库包列表; 适合验证本地构建/拷贝/收集的包。

---

> **提示**:
> - 远端服务器需已安装目标 OS, 且开放 SSH 服务;
> - 仓库模式要求服务器可访问源 RPM 仓库 URL (用于 `curl` 下载 RPM); 本地目录模式无需联网抓包;
> - 服务器需装有 `dnf`/`curl`/`python3`;
> - 默认使用密钥认证模式 (首次自动安装公钥), 若不方便修改远端 `~/.ssh/authorized_keys` 可设 `OE_VM_KEY_AUTH=false` 改用密码直连;
> - 配置也可通过修改 `assets/vm_config.yaml` 持久化, 不必每次用环境变量。
> - 本地目录来源: 环境变量 `OE_LOCAL_DIR` 或 `assets/vm_config.yaml` 的 `source.local_dir`。
