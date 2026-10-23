#!/usr/bin/env python3
"""本机验证虚拟机生命周期管理 —— 配置驱动 (assets/vm_config.yaml)。

仅 local_vm 验证方式 (本机 QEMU 虚拟机) 需要; remote 模式直接 SSH 连接远端
服务器, 不使用本脚本 (vm 段配置被忽略)。

替代 package-verify-guide.md 中手写的 qemu-system-aarch64 命令: 启动参数全部来自
vm_config.yaml 的 `vm` 段, SSH 端口转发 (hostfwd) 与 `ssh.port` 联动,
修改配置文件即可换镜像/改内存/换端口, 无需改代码。

用法:
  python3 vm_ctl.py start [--wait]      # 启动 VM (qemu -daemonize); --wait 等待 SSH 就绪
  python3 vm_ctl.py status              # 查看状态 (pid / qemu monitor / SSH 端口)
  python3 vm_ctl.py stop [--force]      # 优雅关机 (ACPI); --force 让 QEMU 直接退出
  python3 vm_ctl.py restart [--wait]    # stop + start
  python3 vm_ctl.py wait-ssh [secs]     # 等待 SSH 端口就绪 (默认 600s)
  python3 vm_ctl.py monitor "<cmd>"     # 向 QEMU monitor 发命令 (如 "info block")

注意: 当前用户无 /dev/kvm 权限时为 TCG 软模拟, 客户机启动需 3~5 分钟;
串口日志 (vm.serial_log) 出现 "login:" 后再等 1~2 分钟 SSH 才就绪。
"""

import argparse
import os
import re
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import vm_config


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
        print("[start] 提示: 加 --wait 可等待 SSH 就绪; 或手动执行 vm_ctl.py wait-ssh")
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
    print("[stop] 超时仍未停止 (grace=%ss)。可尝试: python3 vm_ctl.py stop --force" % args.grace)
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
def main():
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


if __name__ == "__main__":
    sys.exit(main())
