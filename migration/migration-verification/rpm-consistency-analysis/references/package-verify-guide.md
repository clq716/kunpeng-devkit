# rpm-consistency-analysis 参考文档

补充 `SKILL.md` 的细节: 前置条件、测试用例编写模式、常见命令配方、扩展与排错。

## 前置条件

验证目标由 `assets/vm_config.yaml` 的 `mode` 字段 (或 `OE_VM_MODE` 环境变量) 决定, 二选一:

- **`local_vm` — 本机 QEMU 虚拟机**: 一台可 SSH 的目标 OS 虚拟机
  (默认 `ssh -p 10023 root@127.0.0.1`, 密码 `Catpaw@123456`),
  由 `vm_ctl.py` 启动/管理 (见下文「本机 VM 的创建与管理」)。
- **`remote` (默认) — SSH 直连远端服务器**: 一台已装好目标 OS 的服务器 (架构不限),
  网络可达且开放 SSH 服务。把 `assets/vm_config.yaml` 的 `ssh` 段改成该服务器的
  host/port/user/password/key 即可, 无需本机 VM (`vm` 段被忽略, `vm_ctl.py` 不参与)。
  源 RPM 仓库 (`source.mirror_base`) 的架构需与该服务器一致
  (如 x86_64 服务器配 x86_64 仓库)。

  `remote` 模式支持两种 SSH 认证方式:
  - **`key_auth: true` (默认)**: 首次用密码安装公钥到远端 `~/.ssh/authorized_keys`,
    后续用密钥认证 + ControlMaster 复用, 性能更好 (连接复用, 无密码交互开销)。
  - **`key_auth: false`**: 跳过密钥安装, 每次通过 pty 交互式输入密码认证。
    更简单, 不修改远端服务器配置, 适合共享测试服务器或一次性验证。
    注意: 每次操作都有密码交互开销, 大批量验证时速度比密钥模式慢;
    且远端 sshd 需启用密码认证 (`PasswordAuthentication yes`)。

两种模式共同的配置来源与覆盖方式:

- **配置统一外提到 `assets/vm_config.yaml`** (skill 的唯一配置来源),
  由 `scripts/vm_config.py` (纯标准库 YAML 子集解析器) 加载:
  - `mode` 字段: 验证方式 (`local_vm` / `remote`);
  - `source` 段: 源 OS 名称与 RPM 仓库 URL;
  - `target` 段: 目标 OS 名称;
  - `ssh` 段: SSH 连接信息 (host/port/user/password/key);
  - `vm` 段: 本机 QEMU 虚拟机参数 (镜像/固件/内存/vCPU/VNC/日志/monitor/pidfile,
    供 `vm_ctl.py` 使用, 仅 local_vm 模式);
  - `mirror_base`: RPM 源仓库 URL (向后兼容, 优先级低于 `source.mirror_base`)。

  换验证方式/虚拟机/改端口/换镜像/换源版本只需改 yaml, 无需改代码。

- 临时覆盖仍可用环境变量 (**优先级高于 yaml**, 均可缺省),
  `verify_all.py`/`verify_all_files.py`/`vm_exec.py`/`vm_ctl.py` 均会读取:

  | 变量 | 覆盖字段 | 默认值 (vm_config.yaml) |
  |---|---|---|
  | `OE_VM_MODE` | `mode` (验证方式: remote/local_vm) | `remote` |
  | `OE_VM_HOST` | `ssh.host` | `127.0.0.1` |
  | `OE_VM_PORT` | `ssh.port` | `10023` |
  | `OE_VM_USER` | `ssh.user` | `root` |
  | `OE_VM_PASS` | `ssh.password` | `Catpaw@123456` |
  | `OE_VM_KEY` | `ssh.key` | `~/.ssh/id_ed25519_oe` |
  | `OE_VM_KEY_AUTH` | `ssh.key_auth` (true=密钥认证, false=密码直连) | `true` |
  | `OE_VM_CONFIG` | yaml 文件路径 | `assets/vm_config.yaml` |
  | `OE_REPORTS_DIR` | 报告输出目录 (显式覆盖时间戳目录) | `<工作目录>/reports_YYYYMMDD_HHMM` |
  | `OE_LOCAL_DIR` | 本地 RPM 包目录 (供 `verify_local_dir.py` 使用) | `source.local_dir` |

  RPM 包来源二选一:
  - **仓库模式 (默认)**: 从 `source.mirror_base` 指向的源仓库下载 RPM (`fetch_packages.py`
    抓包 + `verify_all.py`/`verify_all_files.py` 下载验证);
  - **本地目录模式**: 配置 `source.local_dir` 指向本机一个存有 `*.rpm` 的目录,
    用 `verify_local_dir.py` 把本地 RPM 直接 SCP 上传到验证目标后安装验证
    (无需联网抓包, 适合验证本地构建/拷贝/收集的包)。可用 `OE_LOCAL_DIR` 覆盖优先级最高。

  示例 (默认即为 remote 模式, 直接覆盖连接信息即可):

  ```bash
  OE_VM_HOST=10.233.66.57 OE_VM_PORT=22 OE_VM_USER=root OE_VM_PASS='xxx' \
    python3 verify_all.py
  ```

  示例 (密码直连模式, 不修改远端 ~/.ssh/authorized_keys):

  ```bash
  OE_VM_KEY_AUTH=false OE_VM_HOST=10.233.66.57 OE_VM_PORT=22 \
    OE_VM_USER=root OE_VM_PASS='xxx' python3 verify_all.py
  ```

  示例 (切回本机 QEMU 虚拟机模式):

  ```bash
  OE_VM_MODE=local_vm python3 verify_all.py
  ```

- `python3 vm_config.py` 可打印当前生效的完整配置 (JSON, 含 mode, ssh_key_auth 与 target_desc), 便于排查;
  yaml 缺失/语法错时自动回退内置默认值并告警, 不会中断验证。
- 本机无需 `sshpass`/`paramiko`: SSH 通过 Python 标准库 `pty` 处理密码 (见 `scripts/vm_exec.py`)。
- 验证目标内需可达源 RPM 仓库 URL (用于下载 RPM), 且装有 `dnf`/`curl`/`python3`。编译类测试需 `gcc`/`g++`/`make`。

### 本机 VM 的创建与管理 (仅 local_vm 模式)

虚拟机参数全部配置在 `assets/vm_config.yaml` 的 `vm` 段, 用 `vm_ctl.py` 统一管理
(aarch64 宿主机, TCG 软模拟, 因当前用户无 /dev/kvm 权限)。remote 模式下
本机 VM 不参与验证, 本节不适用:

```bash
cd scripts
python3 vm_ctl.py start --wait     # 启动 VM (qemu -daemonize) 并等待 SSH 就绪
python3 vm_ctl.py status           # 查看 pid / monitor 状态 / SSH 端口
python3 vm_ctl.py stop             # 优雅关机 (ACPI); --force 强制 QEMU 退出
python3 vm_ctl.py restart          # 重启
python3 vm_ctl.py wait-ssh         # 单独等待 SSH 就绪 (默认 600s)
python3 vm_ctl.py monitor "info status"   # 向 QEMU monitor 发任意 HMP 命令
```

镜像 (即 `vm.image`): 在 `assets/vm_config.yaml` 中配置, 需为可启动的 qcow2 镜像
(含 GPT+EFI 引导), 如 `openEuler-24.03-LTS-aarch64.qcow2`。

`vm_ctl.py start` 生成的等价命令 (参数与 `assets/vm_config.yaml` 的 `vm` 段一一对应):

```bash
qemu-system-aarch64 -m 16G -smp 8 -machine virt -cpu max \
  -bios /data/wbhz_chenjiahao/rpm_compatibility/QEMU_EFI.fd \
  -hda /data/wbhz_chenjiahao/rpm_compatibility/openEuler-24.03-LTS-aarch64.qcow2 \
  -display vnc=0.0.0.0:23 \
  -net user,hostfwd=tcp::10023-:22 -net nic \
  -serial file:/data/wbhz_chenjiahao/rpm_compatibility/vm_serial.log \
  -monitor unix:/data/wbhz_chenjiahao/rpm_compatibility/qemu-monitor.sock,server,nowait \
  -device virtio-gpu-pci -device nec-usb-xhci -device usb-kbd -device usb-tablet \
  -daemonize -pidfile /data/wbhz_chenjiahao/rpm_compatibility/vm.pid
```

| 资源 | 值 (vm_config.yaml `vm` 段) |
|---|---|
| SSH | 宿主机 `10023` → VM `22` (`ssh.port`, 同时是 hostfwd 端口) |
| VNC | `:23` (端口 5923) (`vm.vnc_display`) |
| 串口日志 | `/data/wbhz_chenjiahao/rpm_compatibility/vm_serial.log` (`vm.serial_log`) |
| QEMU monitor | `/data/wbhz_chenjiahao/rpm_compatibility/qemu-monitor.sock` (`vm.monitor_sock`) |
| PID 文件 | `/data/wbhz_chenjiahao/rpm_compatibility/vm.pid` (`vm.pid_file`) |

> 手动管理也可直接用 ncat (本机无 socat):
> `echo "info status" | ncat -U <monitor_sock>` / `echo "system_powerdown" | ncat -U <monitor_sock>` / `echo "quit" | ncat -U <monitor_sock>`,
> 与 `vm_ctl.py` 等价。

> 注意: TCG 软模拟下客户机启动需 3~5 分钟, 看到 `vm_serial.log` 出现 `login:` 后再等 1~2 分钟 SSH 才就绪。

## 1. 整体架构

```
本机 (CatPaw)                         验证目标 (mode 二选一)
─────────────────                    ──────────────────────────────
assets/vm_config.yaml (mode/ssh/vm/source/target)
  └─ vm_config.py 加载 → 各脚本       local_vm: 本机 QEMU 虚拟机
verify_all.py / verify_all_files.py     (vm_ctl.py 启动, hostfwd SSH)
verify_local_dir.py (本地 *.rpm 上传)  remote: 远端服务器 (已装目标 OS,
  ├─ vm_exec.py (SSH/SCP)             SSH 直连, 无需本机 VM)
  │   key_auth=true: 密钥+ControlMaster  ──────────────────────────
  │   key_auth=false: 密码pty直连       remote 认证方式:
  ├─ vm_ctl.py (仅 local_vm 模式)       key_auth=true (默认):
  ├─ SCP 上传 remote_runner + assets     首次装公钥, 后续密钥+复用
  ├─ (本地目录模式) SCP 上传 *.rpm      key_auth=false:
  │     到 /tmp/oe_verify_local/          每次pty密码认证, 不改远端
  └─ 对每个目标:                         ──────────────────────────
       ssh "python3 remote_runner        目标上运行 remote_runner.py:
            <base64-target-json>"          ├─ RPM 来源二选一:
       解析 __OE_RESULT_JSON_*__ 之间的    │   仓库模式: curl 下载 RPM
       JSON                                 │   本地模式: 用已上传的本地文件
  └─ 生成 Markdown 报告 + 原始 JSON        ├─ rpm -qpi/-qpR 抽取元数据
                                          ├─ dnf install -y (目标 OS 仓库解析依赖)
                                          ├─ 逐用例 sh -c 执行 (exit 0 = 通过)
                                          └─ 成功安装的包保留 (不卸载)
```

> 两种模式下验证目标侧的行为完全一致 (下载 → 安装 → 测试 → 保留),
> 成功安装的包保留在目标系统上不卸载, 以便下游包精确版本依赖 (如 yelp-devel 依赖 yelp = 2:3.34.0-1.oe1) 直接满足。区别仅在目标从哪里来: local_vm 由本机 QEMU 提供并经 hostfwd 转发 SSH,
> remote 直接 SSH 到已装好目标 OS 的服务器。

## 2. 目标定义字段

| 字段 | 必填 | 说明 |
|---|---|---|
| `name` | 是 | 包标识, 用于 `TARGETS` 选择与报告 |
| `category` | 否 | 类别, 显示在汇总表 |
| `description` | 否 | 用途说明, 显示在逐包详情 |
| `rpms` | 是 | RPM 文件名列表 (相对 `MIRROR_BASE`) |
| `local_files` | 否 | **本地目录模式**: RPM 在验证目标上的绝对路径列表 (与 `rpms` 一一对应), 提供后 `remote_runner` 跳过 curl 下载, 直接安装本地文件 |
| `pkg_names` | 否 | 安装后用于 `rpm -q` 验证的包名; 缺省取 `[name]` |
| `assets` | 否 | 需 SCP 上传到 `/tmp/oe_verify_assets/` 的 `scripts/tests/` 下文件名 |
| `tests` | 否 | 测试用例列表 |

测试用例字段:

| 字段 | 说明 |
|---|---|
| `name` | 用例名 (报告显示) |
| `cmd` | shell 命令; **通过条件 = exit code == 0** |
| `timeout` | 秒数; 超时记为失败 (exit 124) |

## 3. 测试用例通过判定 (必须 exit 0)

用例 `cmd` 应自收敛判定, 避免靠人工读输出:

| 场景 | 命令模板 |
|---|---|
| 版本含关键字 | `foo --version 2>&1 \| grep -q 'foo'` |
| 帮助含关键字 | `foo --help 2>&1 \| grep -q 'Usage'` |
| 文件存在 | `test -f /usr/include/foo/foo.h` |
| 库存在 | `test -f /usr/lib64/libfoo.so` |
| 二进制在 PATH | `command -v foo >/dev/null` |
| 多二进制完整性 | `for c in a b c; do command -v $c >/dev/null \|\| exit 1; done` |
| 编译链接 | `g++ -o /tmp/foo /tmp/oe_verify_assets/foo.cpp -lfoo` |
| 程序输出含串 | `/tmp/foo --x=y 2>&1 \| grep -qx y` (`-x` 整行匹配) |
| 程序输出 == 哈希 | `/tmp/hash 2>&1 \| grep -q 2cf24dba…` |
| 后台事件触发 | `sh -c '启动监控 & sleep 1; 触发事件; wait $!; grep -q 事件 /tmp/out'` |
| 长运行命令 | `timeout N sh -c '…' \| grep -q …` |

> `grep -q` 成功返回 0, 失败返回 1, 正好做通过判定。

## 4. 编译类测试约定

- 源码放 `scripts/tests/<name>.cpp`, 在目标定义的 `assets` 列出。
- 编排器 (`verify_all.py` / `verify_all_files.py`) 自动 SCP 到 VM 的 `/tmp/oe_verify_assets/<name>.cpp`。
- 用例 `cmd` 引用该绝对路径即可, 例:
  `g++ -o /tmp/foo_test /tmp/oe_verify_assets/foo_test.cpp -lfoo -lpthread`
- 链接库缺符号时, 报告的"输出摘要"会展示 `undefined reference` 之类, 便于定位。

## 5. 安装方式说明

- **一律使用 `dnf install -y <本地rpm文件>`**: 由**目标 OS 仓库**解析并安装依赖, 最贴近"在目标 OS 上安装该包"的真实场景。
- **RPM 文件来源两种模式** (由编排器决定):
  - **仓库模式** (`verify_all.py` / `verify_all_files.py`): 验证目标上用 `curl` 从 `mirror_base` 下载 RPM 到临时目录;
  - **本地目录模式** (`verify_local_dir.py`): 编排器把本机 `*.rpm` 逐个 SCP 上传到验证目标的 `/tmp/oe_verify_local/`,
    目标定义带 `local_files` 字段 (远端绝对路径), `remote_runner` 跳过下载、直接安装本地文件。
    本地元数据在**本机**用 `rpm -qp`/`-qpR`/`-qlp` 抽取 (无需联网), 跳过规则/通用用例与仓库模式一致。
- 一致性分析**禁止使用 `rpm -ivh --nodeps`** 安装: 依赖缺失的包即使 --nodeps 强装成功, 实际运行时也会因缺失共享库/符号而功能不可用。只有 dnf 能解析全部依赖才算兼容, 才能保证安装的包功能可用。
- 安装成功判定 = `rpm -q <精确 NEVRA: name-version-release.arch>` 退出码 0 (而不仅看 dnf 退出码, 因 scriptlet 失败时 dnf 仍可能 Complete)。**必须用精确 NEVRA 而非仅 `rpm -q <pkg_names>`**: 目标 OS 可能自带同名不同版本的原生包 (如 22.03 自带 glib2-2.68.1), 仅按包名查询会误判 20.03 RPM 安装成功 (dnf 实际失败却报 pass)。
- 成功安装的包**保留在目标系统上不卸载** (不做 `dnf remove`), 以便下游包精确版本依赖 (如 yelp-devel 依赖 yelp = 2:3.34.0-1.oe1) 直接满足; 报告记录"保留"。

## 6. 新增更多包

在 `scripts/test_registry.py` 的 `SPECIFIC` 字典中按包名 key 追加一项即可。建议覆盖多种形态:
- 纯 CLI 工具 (版本 + 功能运行)
- 库 (+`-devel`, 编译 + 已知输出比对)
- 服务类 (可选: `systemctl start` + 端口/进程检查 —— 注意验证目标上 systemd 行为)

## 7. 排错

| 现象 | 可能原因 / 处理 |
|---|---|
| 配置不生效 / 连错机器 / 验证方式不对 | `python3 vm_config.py` 查看生效配置 (含 mode, ssh_key_auth); 环境变量 `OE_VM_*` 优先级高于 yaml (`OE_VM_MODE=remote` 可临时切到远端服务器); `OE_VM_CONFIG` 可指向其他 yaml; yaml 语法错会回退默认并告警 |
| VM 未启动 (仅 local_vm) | `python3 vm_ctl.py status` 检查; `python3 vm_ctl.py start --wait` 启动 (TCG 需 3~5 分钟)。remote 模式不适用本条, 改查 ssh 段与网络连通性 |
| remote 模式连不上远端服务器 | 检查 `assets/vm_config.yaml` 的 `ssh` 段 (或 `OE_VM_HOST/PORT/USER/PASS`)、网络/防火墙/安全组、服务器 SSH 服务与账号凭据 |
| key_auth=false 认证失败 | 确认远端 sshd 启用了密码认证 (`PasswordAuthentication yes`, 检查 `/etc/ssh/sshd_config`); 或改用 `key_auth=true` (自动安装公钥) |
| `overall=error`, error 含 `no JSON block` | SSH 未连上 / 超时。检查 `OE_VM_*` 与验证目标是否可达; 调大 `deadline` |
| `overall=download_failed` | 验证目标无法访问源仓库; 检查 `curl` 与网络/代理; 确认源仓库架构与目标一致。本地目录模式不下载, 不适用此错误 |
| 本地目录无 `*.rpm` / 目录不存在 | `verify_local_dir.py` 报错终止; 检查 `OE_LOCAL_DIR` / `source.local_dir` 指向与目录内容 |
| 本地 RPM 非合法包 | 计划阶段 `rpm -qp` 解析失败, 该文件被标记异常跳过; 检查文件是否损坏或误放 HTML/下载页 |
| 本地模式 `overall=install_failed` | 与仓库模式同因 (依赖不满足); 本地包通常为自定义/旧版构建, 注意 `nothing provides` 是否因目标 OS 缺对应源版本依赖 |
| `overall=corrupt` | RPM 包完整性校验失败 (rpm -K --nosignature 报 digest 错误), 文件损坏/被篡改/下载截断; 重新下载或检查仓库源文件 |
| `overall=disk_full` | 验证目标磁盘空间不足; `df -h` 清理临时目录/日志后重试 |
| `overall=install_failed` | 依赖在目标 OS 不满足; 看 `install.stderr`/`stdout` 的 `Error:`/`conflicts` |
| 用例 `fail` 且 `timed_out=true` | 命令卡住; 在 `cmd` 显式加 `timeout N` 或调大用例 `timeout` |
| 编译用例 `undefined reference` | 链接库顺序/缺 `-l`; 检查 `pkg-config` 或 `-devel` 是否装上 |
| 密码提示泄漏到报告 | 正常现象, 仅影响 stdout 显示; JSON 经 `__OE_RESULT_JSON_*__` 标记精确提取, 不受影响 |
| SSH 偶发卡死 | `vm_exec._spawn` 已用非阻塞 fd + `waitpid(WNOHANG)` + `deadline` 看门狗; 必要时调大 `deadline` 参数 |

## 8. 报告产物

报告输出到**工作目录下的时间戳目录 `reports_YYYYMMDD_HHMM/`** (精确到分, 用于区分不同批次的验证结果; 而非技能目录)。
`fetch_packages.py` 每次抓取新建一个时间戳目录, `verify_all.py` / `verify_all_files.py` / `verify_local_dir.py` / `gen_summary.py` 默认复用该目录;
可用 `--new-run` 强制新建目录 (并从上一会话拷贝数据文件), 也可用环境变量 `OE_REPORTS_DIR` 显式覆盖:

- `reports_<时间戳>/report_<包名>.md` / `report_<file_stem>.md` —— Markdown 报告 (环境信息 / 总体结论 / 汇总表 / 逐包详情)。
- `reports_<时间戳>/results_<包名>.json` / `results_<file_stem>.json` —— 原始结果 (env + 每个 target 完整字段), 便于二次处理或入 CI。
- `reports_<时间戳>/report_summary.md` —— 汇总报告 (由 `gen_summary.py` 生成; 默认汇总当前会话目录, `--dir reports_<时间戳>` 可汇总历史目录)。
- `reports_<时间戳>/packages.json` —— RPM 包清单 (仓库模式由 `fetch_packages.py` 生成; **本地目录模式由 `verify_local_dir.py` 生成**, 含 `mode:"local_dir"`/`local_dir`/`source_desc` 字段)。
- `reports_<时间戳>/catalog.json` —— RPM 元数据目录 (仓库模式由 `catalog_build.py` 生成; 本地目录模式由 `verify_local_dir.py` 直接生成本地 `rpm -qp` 元数据)。
