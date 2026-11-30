"""验证目标统一入口 = 远程命令执行 (原 vm_exec.py) + 本机 VM 生命周期管理 (原 vm_ctl.py)。

SSH command executor for the verification target
(local QEMU VM or a remote server with the target OS), 以及本机验证虚拟机的
生命周期管理 —— 配置驱动 (assets/vm_config.yaml)。本模块由 vm_exec.py 与
vm_ctl.py 合并而成, 分两部分:
  - 执行部分 (exec / --put / --get): 在验证目标上执行远程命令、上传/下载文件;
  - 管理部分 (start / status / stop / restart / wait-ssh / monitor):
    仅 local_vm 验证方式 (本机 QEMU 虚拟机) 需要; remote 模式直接 SSH 连接
    远端服务器, 不使用管理子命令 (vm 段配置被忽略)。

两种 SSH 认证模式 (由 vm_config.yaml 的 `ssh.key_auth` 或环境变量 `OE_VM_KEY_AUTH` 控制):

  key_auth=true  (default):
    Install a dedicated SSH public key onto the target ONCE
    (using a pty to feed the password), then run all subsequent ssh/scp
    calls key-based with `ControlMaster` connection multiplexing.
    Best performance; modifies target's ~/.ssh/authorized_keys.

  key_auth=false (remote mode only):
    Skip key installation; use password authentication via pty for
    every ssh/scp call. Simpler; does NOT modify the target server.
    Suitable for shared test servers or one-off verification.

仅使用 Python 标准库。

连接信息来自 assets/vm_config.yaml (验证环境配置的唯一来源, 见 vm_config.py),
并可用环境变量覆盖 (最高优先级):
  OE_VM_MODE      (yaml: mode, default remote;
                   local_vm = 本机 QEMU 虚拟机, remote = SSH 直连远端服务器)
  OE_VM_HOST      (yaml: ssh.host, default 127.0.0.1)
  OE_VM_PORT      (yaml: ssh.port, default 10023)
  OE_VM_USER      (yaml: ssh.user, default root)
  OE_VM_PASS      (yaml: ssh.password, default Catpaw@123456)
  OE_VM_KEY       (yaml: ssh.key, default ~/.ssh/id_ed25519_oe)
  OE_VM_KEY_AUTH  (yaml: ssh.key_auth, default true;
                   remote 模式下设为 false 可跳过密钥安装, 直接用密码认证)

用法 (CLI):
  # 远程执行 (替代原 vm_exec.py)
  python3 vm.py exec "remote command"      # 在验证目标上执行命令 (多个参数以空格拼接)
  python3 vm.py --put local remote         # 上传文件 (scp)
  python3 vm.py --get remote local         # 下载文件 (scp)

  # 本机 VM 管理 (替代原 vm_ctl.py; 子命令与参数完全不变)
  python3 vm.py start [--wait] [--wait-timeout SECS]   # 启动 VM (qemu -daemonize); --wait 等待 SSH 就绪 (默认 600s)
  python3 vm.py status                                 # 查看状态 (pid / qemu monitor / SSH 端口)
  python3 vm.py stop [--force] [--grace SECS]          # 优雅关机 (ACPI); --force 让 QEMU 直接退出 (grace 默认 120s)
  python3 vm.py restart [--wait] ...                   # stop + start (支持 start/stop 的全部选项)
  python3 vm.py wait-ssh [secs]                        # 等待 SSH 端口就绪 (默认 600s)
  python3 vm.py monitor "<cmd>"                          # 向 QEMU monitor 发 HMP 命令, 如 "info status" / "info block"

  无参数或未知子命令: 打印本 usage (模块 docstring) 并返回 2。

HMP 用法 (QEMU human monitor: 经 unix socket 的 HMP 文本协议, socket 路径取
vm_config.yaml 的 `vm.monitor_sock`, 仅 VM 运行中可用):
  python3 vm.py monitor "info status"     # 查看 VM 运行状态
  python3 vm.py monitor "info block"      # 查看块设备

管理子命令替代 package-verify-guide.md 中手写的 qemu-system-aarch64 命令:
启动参数全部来自 vm_config.yaml 的 `vm` 段, SSH 端口转发 (hostfwd) 与 `ssh.port`
联动, 修改配置文件即可换镜像/改内存/换端口, 无需改代码。

注意: 当前用户无 /dev/kvm 权限时为 TCG 软模拟, 客户机启动需 3~5 分钟;
串口日志 (vm.serial_log) 出现 "login:" 后再等 1~2 分钟 SSH 才就绪。

编程接口 (供 verify.py 等编排脚本 import):
  vm.target_ready()                # 预检: TCP 探测 + SSH 认证 + 远程回显
  vm.ensure_key_auth()             # idempotent (key install or password test)
  code = vm.run_remote(cmd)        # prints output, returns exit code
  code, out = vm.run_capture(cmd)  # returns (exit_code, combined_output)
  code = vm.scp_put(local, remote)
  code = vm.scp_get(remote, local)
  vm.close_master()                # 关闭 ControlMaster 复用 socket (可选清理, 仅密钥认证模式)
"""

import argparse
import errno
import fcntl
import os
import pty
import re
import select
import signal
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import vm_config

# =========================================================================== #
# 第一部分: 远程命令执行 (原 vm_exec.py)
# =========================================================================== #
_cfg = vm_config.ssh_config()
HOST = _cfg["host"]
PORT = str(_cfg["port"])
USER = _cfg["user"]
PASS = _cfg["password"]
KEY = os.path.expanduser(_cfg["key"])
SOCKET = "/tmp/oe_vm_mux_%d" % os.getpid()
KEY_AUTH = vm_config.ssh_key_auth()  # True=密钥认证, False=密码直连

# --------------------------------------------------------------------------- #
# pty-based password helper (for key install AND password-mode ssh/scp)
# --------------------------------------------------------------------------- #
def _spawn(argv, password, deadline=120):
    pid, fd = pty.fork()
    if pid == 0:
        try:
            os.execvp(argv[0], argv)
        except Exception:
            os._exit(127)
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    output = bytearray()
    sent = False
    t0 = time.monotonic()

    def _drain():
        while True:
            try:
                d = os.read(fd, 4096)
            except OSError:
                return
            if not d:
                return
            output.extend(d)

    while True:
        if time.monotonic() - t0 > deadline:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            break
        r, _, _ = select.select([fd], [], [], 3.0)
        if fd in r:
            try:
                data = os.read(fd, 4096)
            except OSError as e:
                if e.errno == errno.EAGAIN:
                    continue
                break
            if not data:
                _drain()
                break
            output.extend(data)
            tail = bytes(output[-80:]).decode("utf-8", "replace")
            text = data.decode("utf-8", "replace")
            if not sent and ("assword" in tail or "passcode" in tail.lower()
                             or "assword" in text):
                os.write(fd, (password + "\n").encode())
                sent = True
        else:
            try:
                wpid, _ = os.waitpid(pid, os.WNOHANG)
                if wpid == pid:
                    _drain()
                    break
            except OSError:
                break
    try:
        _, status = os.waitpid(pid, 0)
        exit_code = os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else (status >> 8)
    except OSError:
        exit_code = 1
    return exit_code, output.decode("utf-8", "replace")


# --------------------------------------------------------------------------- #
# SSH option builders
# --------------------------------------------------------------------------- #
def _key_opts():
    """密钥认证模式的 SSH 选项 (IdentityFile + ControlMaster 复用)."""
    return [
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR",
        "-o", "BatchMode=yes",
        "-o", "PreferredAuthentications=publickey",
        "-o", "IdentityFile=" + KEY,
        "-o", "ControlMaster=auto",
        "-o", "ControlPath=" + SOCKET,
        "-o", "ControlPersist=600",
        "-o", "ConnectTimeout=15",
        "-p", PORT,
    ]


def _passwd_opts():
    """密码认证模式的 SSH 选项 (不使用 IdentityFile / ControlMaster,
    而是依赖 pty 交互式输入密码或 ~/.ssh/config 中的已有配置)。

    当 key_auth=false (remote 模式) 时使用此选项集:
    - 不指定 IdentityFile: 让 ssh 自行选择 (如 ~/.ssh/config 或 ssh-agent)
    - 不使用 ControlMaster: 每次连接独立 (因 pty 模式无法复用连接)
    - 不限制 PreferredAuthentications: 允许 password / publickey / keyboard-interactive 等
    """
    return [
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR",
        "-o", "ConnectTimeout=15",
        "-p", PORT,
    ]


# --------------------------------------------------------------------------- #
# authentication helpers
# --------------------------------------------------------------------------- #
def _test_key_auth():
    """Return True if key-based auth already works."""
    if not os.path.exists(KEY) or not os.path.exists(KEY + ".pub"):
        return False
    r = subprocess.run(
        ["ssh"] + _key_opts() + ["%s@%s" % (USER, HOST), "true"],
        capture_output=True, text=True, timeout=30,
    )
    return r.returncode == 0


def _test_passwd_auth():
    """Return True if password-based (or ssh-config-based) auth works.

    不修改远端服务器, 仅用 pty 测试能否通过密码或已有 SSH 配置连接。
    """
    argv = ["ssh"] + _passwd_opts() + ["%s@%s" % (USER, HOST), "echo __OE_SSH_OK__"]
    code, out = _spawn(argv, PASS, deadline=30)
    return code == 0 and "__OE_SSH_OK__" in out


def ensure_key_auth():
    """确保 SSH 认证可用 (idempotent)。

    当 KEY_AUTH=True (默认): 安装公钥到远端, 后续用密钥认证 (性能更好)。
    当 KEY_AUTH=False (remote + key_auth=false): 跳过密钥安装,
        仅测试密码认证是否可用, 不修改远端 ~/.ssh/authorized_keys。
    """
    if not KEY_AUTH:
        # key_auth=false: 跳过密钥安装, 仅测试密码/ssh-config 认证
        if _test_passwd_auth():
            return True
        raise RuntimeError(
            "password/ssh-config auth failed for %s@%s:%s; "
            "check OE_VM_HOST/PORT/USER/PASS or ~/.ssh/config"
            % (USER, HOST, PORT))
    # key_auth=true: 安装公钥到远端 (原有逻辑)
    if _test_key_auth():
        return True
    # generate a key if needed
    if not os.path.exists(KEY):
        subprocess.run(["ssh-keygen", "-t", "ed25519", "-f", KEY, "-N", "", "-q"],
                       check=False, capture_output=True)
    pub = open(KEY + ".pub").read().strip()
    # install pubkey onto the target using password (one-time)
    remote = (
        "umask 077; mkdir -p ~/.ssh; "
        "grep -qF '%s' ~/.ssh/authorized_keys 2>/dev/null || "
        "echo '%s' >> ~/.ssh/authorized_keys; "
        "chmod 700 ~/.ssh; chmod 600 ~/.ssh/authorized_keys; "
        "echo INSTALLED"
    ) % (pub, pub)
    argv = ["ssh", "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
            "-p", PORT, "%s@%s" % (USER, HOST), remote]
    code, out = _spawn(argv, PASS, deadline=60)
    if code != 0 and "INSTALLED" not in out:
        raise RuntimeError("failed to install SSH key (exit=%d): %s" % (code, out[-500:]))
    # verify
    if not _test_key_auth():
        raise RuntimeError("key auth still not working after install")
    return True


# --------------------------------------------------------------------------- #
# target readiness preflight (mode-aware)
# --------------------------------------------------------------------------- #
def _print_target_hint(mode):
    """按验证方式打印连接失败时的排查建议。"""
    if mode == "remote":
        print("[target] remote 模式目标为远端服务器, 请检查:\n"
              "  1) vm_config.yaml 的 ssh 段 (host/port/user/password/key/key_auth) 或 OE_VM_* 环境变量;\n"
              "  2) 本机到该服务器的网络连通性 (ping / 防火墙 / 安全组);\n"
              "  3) 服务器已开放 SSH 服务且账号密码/密钥可用;\n"
              "  4) 若 key_auth=false, 确认密码认证未被远端 sshd 禁用 (PasswordAuthentication yes)。")
    else:
        print("[target] local_vm 模式目标为本机 QEMU 虚拟机, 请先启动:\n"
              "  python3 vm.py start --wait        (TCG 软模拟启动需 3~5 分钟)")


def target_ready(deadline=30):
    """验证目标就绪预检 (编排器运行前调用)。

    依次检查:
      1. TCP 端口可达 (快速失败, 避免密码交互阶段长时间挂起);
      2. SSH 认证可用 (key_auth=true 时安装密钥, false 时测试密码认证);
      3. 远程命令可执行 (echo 回显)。

    目标由 vm_config.yaml 的 `mode` (或 OE_VM_MODE) 决定:
      local_vm : 本机 QEMU 虚拟机 (未启动时提示 vm.py start --wait);
      remote   : SSH 直连远端服务器 (失败提示检查 ssh 段/OE_VM_*/网络)。

    返回 True 表示就绪; 失败时打印模式相关的排查建议并返回 False。
    """
    mode = vm_config.mode()
    # 1) TCP 端口探测
    try:
        with socket.create_connection((HOST, int(PORT)), timeout=5):
            pass
    except OSError as e:
        print("[target] 错误: TCP %s:%s 不可达 (%s)" % (HOST, PORT, e))
        _print_target_hint(mode)
        return False
    # 2) SSH 认证
    if KEY_AUTH:
        print("[target] 建立 SSH 密钥认证 (一次性) ...")
    else:
        print("[target] 测试 SSH 密码认证 (key_auth=false, 不修改远端服务器) ...")
    try:
        ensure_key_auth()
    except Exception as e:
        print("[target] 错误: SSH 认证失败: %s" % e)
        _print_target_hint(mode)
        return False
    # 3) 远程命令执行
    code, out = run_capture("echo __OE_READY_OK__", deadline=deadline)
    if code != 0 or "__OE_READY_OK__" not in out:
        print("[target] 错误: 远程命令执行失败 (exit=%s)" % code)
        _print_target_hint(mode)
        return False
    auth_mode = "密钥" if KEY_AUTH else "密码"
    print("[target] 验证目标就绪: %s@%s:%s (%s, %s认证)"
          % (USER, HOST, PORT, vm_config.mode_label(), auth_mode))
    return True


# --------------------------------------------------------------------------- #
# low-level SSH/SCP runners (key-based or password-based)
# --------------------------------------------------------------------------- #
def _run_ssh_key(command, deadline):
    """密钥认证模式: ssh + key_opts + ControlMaster 复用."""
    argv = ["ssh"] + _key_opts() + ["%s@%s" % (USER, HOST), command]
    return subprocess.run(argv, capture_output=True, text=True, timeout=deadline)


def _run_ssh_passwd(command, deadline):
    """密码认证模式: ssh + passwd_opts, 通过 pty 交互式输入密码."""
    argv = ["ssh"] + _passwd_opts() + ["%s@%s" % (USER, HOST), command]
    return _spawn(argv, PASS, deadline=deadline)


def _scp_put_key(local, remote, deadline):
    """密钥认证模式: scp put."""
    argv = [
        "scp",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR",
        "-o", "BatchMode=yes",
        "-o", "PreferredAuthentications=publickey",
        "-o", "IdentityFile=" + KEY,
        "-o", "ControlMaster=auto",
        "-o", "ControlPath=" + SOCKET,
        "-o", "ControlPersist=600",
        "-o", "ConnectTimeout=15",
        "-P", PORT,
        local, "%s@%s:%s" % (USER, HOST, remote),
    ]
    return subprocess.run(argv, capture_output=True, text=True, timeout=deadline)


def _scp_put_passwd(local, remote, deadline):
    """密码认证模式: scp put, 通过 pty 交互式输入密码."""
    argv = [
        "scp",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR",
        "-o", "ConnectTimeout=15",
        "-P", PORT,
        local, "%s@%s:%s" % (USER, HOST, remote),
    ]
    return _spawn(argv, PASS, deadline=deadline)


def _scp_get_key(remote, local, deadline):
    """密钥认证模式: scp get."""
    argv = [
        "scp",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR",
        "-o", "BatchMode=yes",
        "-o", "PreferredAuthentications=publickey",
        "-o", "IdentityFile=" + KEY,
        "-o", "ControlMaster=auto",
        "-o", "ControlPath=" + SOCKET,
        "-o", "ControlPersist=600",
        "-o", "ConnectTimeout=15",
        "-P", PORT,
        "%s@%s:%s" % (USER, HOST, remote), local,
    ]
    return subprocess.run(argv, capture_output=True, text=True, timeout=deadline)


def _scp_get_passwd(remote, local, deadline):
    """密码认证模式: scp get, 通过 pty 交互式输入密码."""
    argv = [
        "scp",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR",
        "-o", "ConnectTimeout=15",
        "-P", PORT,
        "%s@%s:%s" % (USER, HOST, remote), local,
    ]
    return _spawn(argv, PASS, deadline=deadline)


# --------------------------------------------------------------------------- #
# public command runners (dispatch by KEY_AUTH)
# --------------------------------------------------------------------------- #
def run_remote(command, deadline=900):
    ensure_key_auth()
    try:
        if KEY_AUTH:
            p = _run_ssh_key(command, deadline)
            out = (p.stdout or "") + (p.stderr or "")
            rc = p.returncode
        else:
            rc, out = _run_ssh_passwd(command, deadline)
        if out:
            sys.stdout.write(out)
            sys.stdout.flush()
        return rc
    except subprocess.TimeoutExpired:
        sys.stdout.write("[vm_exec] command timed out after %ss: %s\n" % (deadline, command))
        return 124


def run_capture(command, deadline=900):
    """Like run_remote but returns (exit_code, output) without printing."""
    ensure_key_auth()
    try:
        if KEY_AUTH:
            p = _run_ssh_key(command, deadline)
            out = (p.stdout or "") + (p.stderr or "")
            rc = p.returncode
        else:
            rc, out = _run_ssh_passwd(command, deadline)
        return rc, out
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or "") + (e.stderr or "")
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        return 124, out + "\n[vm_exec] timed out after %ss\n" % deadline


def scp_put(local, remote, deadline=300):
    ensure_key_auth()
    try:
        if KEY_AUTH:
            p = _scp_put_key(local, remote, deadline)
            out = (p.stdout or "") + (p.stderr or "")
            rc = p.returncode
        else:
            rc, out = _scp_put_passwd(local, remote, deadline)
        if out:
            sys.stdout.write(out)
            sys.stdout.flush()
        return rc
    except subprocess.TimeoutExpired:
        return 124


def scp_get(remote, local, deadline=300):
    ensure_key_auth()
    try:
        if KEY_AUTH:
            p = _scp_get_key(remote, local, deadline)
            out = (p.stdout or "") + (p.stderr or "")
            rc = p.returncode
        else:
            rc, out = _scp_get_passwd(remote, local, deadline)
        if out:
            sys.stdout.write(out)
        return rc
    except subprocess.TimeoutExpired:
        return 124


def close_master():
    """Close the ControlMaster socket (optional cleanup, key_auth mode only)."""
    if not KEY_AUTH:
        return  # password mode has no ControlMaster
    try:
        subprocess.run(
            ["ssh", "-S", SOCKET, "-O", "exit", "%s@%s" % (USER, HOST)],
            capture_output=True, timeout=10,
        )
    except Exception:
        pass


def exec_main(args):
    """远程执行入口 (原 vm_exec.py 的 main): exec <命令...> / --put / --get。

    args 为不含脚本名的参数列表; 只有 exec 而没有命令时视为无效用法, 返回 2。
    """
    cmd, rest = args[0], args[1:]
    if cmd == "--put":
        return scp_put(rest[0], rest[1])
    if cmd == "--get":
        return scp_get(rest[0], rest[1])
    if not rest:
        print(__doc__)
        return 2
    return run_remote(" ".join(rest))


# =========================================================================== #
# 第二部分: 本机 VM 生命周期管理 (原 vm_ctl.py)
# =========================================================================== #
# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def _read_pid(cfg):
    """读 pidfile, 返回 (pid or None, alive)。"""
    path = cfg.get("pid_file")
    if not path or not os.path.isfile(path):
        return None, False
    try:
        pid = int(open(path).read().strip() or 0)
    except (OSError, ValueError):
        return None, False
    if pid <= 0:
        return None, False
    try:
        os.kill(pid, 0)  # 信号 0 仅探测进程存在
        return pid, True
    except OSError:
        return pid, False


def _tcp_open(host, port, timeout=3.0):
    """探测 TCP 端口是否可连 (用于 SSH 就绪检测)。"""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _monitor_cmd(cfg, cmd, timeout=3.0):
    """向 QEMU monitor (unix socket, HMP 文本协议) 发一条命令。

    返回 (ok, text): ok=False 表示 monitor 不可达 (socket 不存在/连接失败);
    text 为命令回显之后的输出 (已去除 banner、逐字符回显与 "(qemu)" 提示符)。
    """
    sock_path = cfg.get("monitor_sock")
    if not sock_path or not os.path.exists(sock_path):
        return False, ""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(0.5)
        s.connect(sock_path)
    except OSError:
        s.close()
        return False, ""
    try:
        s.sendall((cmd + "\n").encode())
        buf = b""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                d = s.recv(4096)
            except socket.timeout:
                # 短暂静默且已收到命令回显 → 输出结束
                if cmd.encode() in buf:
                    break
                continue
            if not d:
                break
            buf += d
            if buf.count(b"(qemu)") >= 2:
                break
    except OSError:
        return False, ""
    finally:
        s.close()
    text = buf.decode("utf-8", "replace")
    # 清理 CR / ANSI 转义序列 (HMP 终端控制残留)
    text = text.replace("\r", "\n")
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)
    # 取命令最后一次回显之后的内容: 跳过 banner 与 HMP 逐字符行回显
    idx = text.rfind(cmd)
    if idx >= 0:
        text = text[idx + len(cmd):]
    lines = [l.strip() for l in text.splitlines()
             if l.strip() and l.strip() != "(qemu)"]
    return True, "\n".join(lines).strip()


def _qemu_argv(ssh_cfg, vm_cfg):
    """根据配置构造 qemu 启动命令行 (对应原手写命令, 参数一一对应)。"""
    argv = [
        vm_cfg.get("qemu_bin", "qemu-system-aarch64"),
        "-m", str(vm_cfg.get("memory", "16G")),
        "-smp", str(vm_cfg.get("smp", 8)),
        "-machine", str(vm_cfg.get("machine", "virt")),
        "-cpu", str(vm_cfg.get("cpu", "max")),
        "-bios", vm_cfg["bios"],
        "-hda", vm_cfg["image"],
        "-display", "vnc=0.0.0.0:%s" % vm_cfg.get("vnc_display", 23),
        "-net", "user,hostfwd=tcp::%s-:22" % ssh_cfg["port"],
        "-net", "nic",
        "-serial", "file:%s" % vm_cfg["serial_log"],
        "-monitor", "unix:%s,server,nowait" % vm_cfg["monitor_sock"],
    ]
    for dev in vm_cfg.get("extra_devices") or []:
        argv += ["-device", str(dev)]
    argv += ["-daemonize", "-pidfile", vm_cfg["pid_file"]]
    return argv


def _wait_ssh(ssh_cfg, timeout, label="SSH"):
    """轮询等待 SSH 端口就绪, 返回 True/False。"""
    print("[wait] 等待 %s %s:%s 就绪 (最长 %ss, TCG 软模拟启动需 3~5 分钟) ..."
          % (label, ssh_cfg["host"], ssh_cfg["port"], timeout))
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if _tcp_open(ssh_cfg["host"], ssh_cfg["port"]):
            print("[wait] %s 就绪 (耗时 %.0fs)" % (label, time.monotonic() - t0))
            return True
        time.sleep(5)
    print("[wait] 超时: %s 端口 %s:%s 未就绪" % (label, ssh_cfg["host"], ssh_cfg["port"]))
    return False


# --------------------------------------------------------------------------- #
# 子命令
# --------------------------------------------------------------------------- #
def cmd_start(args, ssh_cfg, vm_cfg):
    pid, alive = _read_pid(vm_cfg)
    if alive:
        print("[start] VM 已在运行 (pid %d), 跳过启动。用 'stop' 先停止再重启。" % pid)
        return 0
    ok, _ = _monitor_cmd(vm_cfg, "info status")
    if ok:
        print("[start] 检测到 QEMU monitor 有响应但 pidfile 失效, 请先 'stop --force' 清理。")
        return 1
    # 前置检查
    missing = [p for p in ("image", "bios") if not os.path.isfile(vm_cfg.get(p, ""))]
    if missing:
        print("[start] 错误: 配置的文件不存在: %s (见 vm_config.yaml 的 vm 段)"
              % ", ".join("%s=%s" % (m, vm_cfg.get(m)) for m in missing))
        return 1
    # 串口日志/monitor/pidfile 所在目录需存在
    for k in ("serial_log", "monitor_sock", "pid_file"):
        d = os.path.dirname(vm_cfg.get(k, ""))
        if d and not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
    argv = _qemu_argv(ssh_cfg, vm_cfg)
    print("[start] %s" % " ".join(argv))
    r = subprocess.run(argv)
    if r.returncode != 0:
        print("[start] 错误: qemu 启动失败 (exit=%d)" % r.returncode)
        return 1
    pid, alive = _read_pid(vm_cfg)
    print("[start] QEMU 已后台启动 (pid %s)" % pid)
    print("[start] VNC :%s (端口 %s) | 串口日志: %s"
          % (vm_cfg.get("vnc_display"), 5900 + int(vm_cfg.get("vnc_display", 0)),
             vm_cfg["serial_log"]))
    if args.wait:
        if not _wait_ssh(ssh_cfg, args.wait_timeout):
            return 1
        print("[start] 可连接: ssh -p %s %s@%s" % (ssh_cfg["port"], ssh_cfg["user"], ssh_cfg["host"]))
    else:
        print("[start] 提示: 加 --wait 可等待 SSH 就绪; 或手动执行 vm.py wait-ssh")
    return 0


def cmd_status(args, ssh_cfg, vm_cfg):
    pid, alive = _read_pid(vm_cfg)
    print("pid_file   : %s" % vm_cfg.get("pid_file"))
    if alive:
        print("QEMU 进程  : 运行中 (pid %d)" % pid)
    elif pid:
        print("QEMU 进程  : 已退出 (残留 pid %d, pidfile 过期)" % pid)
    else:
        print("QEMU 进程  : 未运行 (无 pidfile)")
    ok, resp = _monitor_cmd(vm_cfg, "info status")
    if ok:
        print("monitor    : %s" % (resp.replace("\n", " | ") if resp else "(命令无输出)"))
    else:
        print("monitor    : 无响应 (%s)" % vm_cfg.get("monitor_sock"))
    ok = _tcp_open(ssh_cfg["host"], ssh_cfg["port"])
    print("SSH 端口   : %s:%s %s"
          % (ssh_cfg["host"], ssh_cfg["port"], "开放 (可连接)" if ok else "未开放"))
    print("镜像       : %s%s" % (vm_cfg.get("image"),
                                  "" if os.path.isfile(vm_cfg.get("image", "")) else " (不存在!)"))
    return 0 if (alive and ok) else (0 if alive else 1)


def cmd_stop(args, ssh_cfg, vm_cfg):
    pid, alive = _read_pid(vm_cfg)
    if not alive:
        # pidfile 失效但 monitor 可能仍有响应 (pidfile 被删/被挪)
        ok, _ = _monitor_cmd(vm_cfg, "info status")
        if not ok:
            print("[stop] VM 未在运行。")
            # 清理可能的残留 pidfile
            if pid and os.path.isfile(vm_cfg.get("pid_file", "")):
                os.unlink(vm_cfg["pid_file"])
            return 0
    action = "quit" if args.force else "system_powerdown"
    label = "强制 QEMU 退出 (quit, 退出前刷盘)" if args.force else "优雅关机 (ACPI, 相当于按电源键)"
    print("[stop] %s ..." % label)
    ok, _ = _monitor_cmd(vm_cfg, action, timeout=5)
    if not ok and alive:
        print("[stop] monitor 无响应, 直接向 pid %d 发 SIGTERM ..." % pid)
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    # 等待进程退出
    t0 = time.monotonic()
    while time.monotonic() - t0 < args.grace:
        p, a = _read_pid(vm_cfg)
        if not a:
            print("[stop] VM 已停止 (耗时 %.0fs)" % (time.monotonic() - t0))
            return 0
        time.sleep(3)
    print("[stop] 超时仍未停止 (grace=%ss)。可尝试: python3 vm.py stop --force" % args.grace)
    return 1


def cmd_restart(args, ssh_cfg, vm_cfg):
    rc = cmd_stop(args, ssh_cfg, vm_cfg)
    if rc != 0:
        return rc
    time.sleep(2)
    return cmd_start(args, ssh_cfg, vm_cfg)


def cmd_wait_ssh(args, ssh_cfg, vm_cfg):
    return 0 if _wait_ssh(ssh_cfg, args.timeout) else 1


def cmd_monitor(args, ssh_cfg, vm_cfg):
    ok, resp = _monitor_cmd(vm_cfg, args.command, timeout=5)
    if not ok:
        print("[monitor] 无响应 (%s); VM 是否在运行?" % vm_cfg.get("monitor_sock"))
        return 1
    print(resp if resp else "(命令无输出)")
    return 0


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def ctl_main():
    """本机 VM 管理入口 (原 vm_ctl.py 的 main): 解析 sys.argv 中的管理子命令。"""
    ap = argparse.ArgumentParser(description="验证虚拟机生命周期管理 (配置: vm_config.yaml)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("start", help="启动 VM (qemu -daemonize)")
    p.add_argument("--wait", action="store_true", help="启动后等待 SSH 就绪")
    p.add_argument("--wait-timeout", type=int, default=600, metavar="SECS",
                   help="等待 SSH 的超时秒数 (默认 600)")
    p.set_defaults(func=cmd_start)

    p = sub.add_parser("status", help="查看 VM 状态")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("stop", help="优雅关机 (ACPI)")
    p.add_argument("--force", action="store_true", help="强制 QEMU 退出 (quit)")
    p.add_argument("--grace", type=int, default=120, metavar="SECS",
                   help="等待关机完成的秒数 (默认 120)")
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser("restart", help="stop + start")
    p.add_argument("--wait", action="store_true", help="启动后等待 SSH 就绪")
    p.add_argument("--wait-timeout", type=int, default=600, metavar="SECS")
    p.add_argument("--force", action="store_true", help="停止时强制 QEMU 退出")
    p.add_argument("--grace", type=int, default=120, metavar="SECS")
    p.set_defaults(func=cmd_restart)

    p = sub.add_parser("wait-ssh", help="等待 SSH 端口就绪")
    p.add_argument("timeout", type=int, nargs="?", default=600, metavar="SECS")
    p.set_defaults(func=cmd_wait_ssh)

    p = sub.add_parser("monitor", help="向 QEMU monitor 发命令")
    p.add_argument("command", help="HMP 命令, 如 'info status' / 'info block'")
    p.set_defaults(func=cmd_monitor)

    args = ap.parse_args()
    ssh_cfg = vm_config.ssh_config()
    vm_cfg = vm_config.vm_config()
    if vm_config.mode() == "remote":
        key_auth_hint = ""
        if not vm_config.ssh_key_auth():
            key_auth_hint = " (key_auth=false, 使用密码认证)"
        print("[vm_ctl] 提示: 当前验证方式为 remote (SSH 直连远端服务器%s), "
              "本机 VM 不参与验证; 本脚本仅管理 `vm` 段定义的本机 QEMU 虚拟机。" % key_auth_hint)
    return args.func(args, ssh_cfg, vm_cfg)


# =========================================================================== #
# 统一入口
# =========================================================================== #
# 本机 VM 管理子命令 (原样交给 ctl_main, 参数不变)
_CTL_SUBCOMMANDS = ("start", "status", "stop", "restart", "wait-ssh", "monitor")


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 2
    if args[0] in ("exec", "--put", "--get"):
        return exec_main(args)
    if args[0] in _CTL_SUBCOMMANDS:
        return ctl_main()
    print("未知子命令: %s" % args[0], file=sys.stderr)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
