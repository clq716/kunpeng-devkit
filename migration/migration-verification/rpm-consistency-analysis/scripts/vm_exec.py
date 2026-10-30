#!/usr/bin/env python3
"""SSH command executor for the verification target
(local QEMU VM or a remote server with the target OS).

Two SSH authentication modes (controlled by vm_config.yaml `ssh.key_auth`
or environment variable `OE_VM_KEY_AUTH`):

  key_auth=true  (default):
    Install a dedicated SSH public key onto the target ONCE
    (using a pty to feed the password), then run all subsequent ssh/scp
    calls key-based with `ControlMaster` connection multiplexing.
    Best performance; modifies target's ~/.ssh/authorized_keys.

  key_auth=false (remote mode only):
    Skip key installation; use password authentication via pty for
    every ssh/scp call. Simpler; does NOT modify the target server.
    Suitable for shared test servers or one-off verification.

Uses only the Python standard library.

Connection info comes from assets/vm_config.yaml (the single source of
verification-environment configuration; see vm_config.py), and can still
be overridden via environment variables (highest priority):
  OE_VM_MODE      (yaml: mode, default remote;
                   local_vm = 本机 QEMU 虚拟机, remote = SSH 直连远端服务器)
  OE_VM_HOST      (yaml: ssh.host, default 127.0.0.1)
  OE_VM_PORT      (yaml: ssh.port, default 10023)
  OE_VM_USER      (yaml: ssh.user, default root)
  OE_VM_PASS      (yaml: ssh.password, default Catpaw@123456)
  OE_VM_KEY       (yaml: ssh.key, default ~/.ssh/id_ed25519_oe)
  OE_VM_KEY_AUTH  (yaml: ssh.key_auth, default true;
                   remote 模式下设为 false 可跳过密钥安装, 直接用密码认证)

Usage (CLI):
  python3 vm_exec.py "remote command"
  python3 vm_exec.py --put local remote
  python3 vm_exec.py --get remote local

Programmatic (imported by verify_all.py / verify_all_files.py):
  vm_exec.target_ready()                # 预检: TCP 探测 + SSH 认证 + 远程回显
  vm_exec.ensure_key_auth()            # idempotent (key install or password test)
  code = vm_exec.run_remote(cmd)        # prints output, returns exit code
  code, out = vm_exec.run_capture(cmd)  # returns (exit_code, combined_output)
  code = vm_exec.scp_put(local, remote)
"""

import os
import sys
import pty
import select
import fcntl
import errno
import signal
import socket
import subprocess
import time

import vm_config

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
              "  python3 vm_ctl.py start --wait    (TCG 软模拟启动需 3~5 分钟)")


def target_ready(deadline=30):
    """验证目标就绪预检 (编排器运行前调用)。

    依次检查:
      1. TCP 端口可达 (快速失败, 避免密码交互阶段长时间挂起);
      2. SSH 认证可用 (key_auth=true 时安装密钥, false 时测试密码认证);
      3. 远程命令可执行 (echo 回显)。

    目标由 vm_config.yaml 的 `mode` (或 OE_VM_MODE) 决定:
      local_vm : 本机 QEMU 虚拟机 (未启动时提示 vm_ctl.py start --wait);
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


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 2
    if args[0] == "--put":
        return scp_put(args[1], args[2])
    if args[0] == "--get":
        return scp_get(args[1], args[2])
    return run_remote(" ".join(args))


if __name__ == "__main__":
    sys.exit(main())
