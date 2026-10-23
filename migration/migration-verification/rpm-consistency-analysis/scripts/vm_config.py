#!/usr/bin/env python3
"""虚拟机环境配置加载器 —— 从 assets/vm_config.yaml 读取, 纯标准库实现。

本机无 PyYAML (且 skill 遵循纯标准库原则), 因此内置一个受限但够用的
YAML 子集解析器, 支持:
  - 缩进嵌套的 mapping (key: value / key: 空值换行嵌套);
  - 列表项 ("- item");
  - 标量: 双引号/单引号字符串 (处理转义)、整数、true/false、null;
  - '#' 注释 (引号内的 '#' 不视为注释)。

配置优先级 (高 → 低):
  1. 环境变量 OE_VM_MODE / OE_VM_HOST / OE_VM_PORT / OE_VM_USER / OE_VM_PASS /
     OE_VM_KEY / OE_VM_KEY_AUTH —— 分别覆盖验证方式与 ssh 段对应字段;
  2. YAML 配置文件 (默认 assets/vm_config.yaml, 可用环境变量
     OE_VM_CONFIG 指定其他路径);
  3. 本模块内置 DEFAULTS (与 vm_config.yaml 保持一致, 文件缺失时兜底)。

编程接口:
  vm_config.load()                 # 完整配置 dict (yaml 深合并 defaults)
  vm_config.mode()                 # 验证方式: remote (远端服务器, 默认) / local_vm (本机 QEMU VM)
  vm_config.mode_label()           # 验证方式中文说明 (日志/报告用)
  vm_config.target_desc()          # 验证目标描述 (含 SSH 连接信息)
  vm_config.ssh_config()           # ssh 段 (已应用环境变量覆盖)
  vm_config.ssh_key_auth()         # 是否使用密钥认证 (remote 模式下生效)
  vm_config.vm_config()            # vm 段 (QEMU 配置, 仅 local_vm 模式)
  vm_config.mirror_base()          # RPM 源仓库 URL 字符串
  vm_config.source_desc()          # RPM 来源描述 (本地目录 / 源仓库 URL)
  vm_config.source_os()            # 源 OS 信息 dict {name, mirror_base, local_dir}
  vm_config.local_dir()            # 本地 RPM 包目录 (source.local_dir / OE_LOCAL_DIR)
  vm_config.target_os()            # 目标 OS 信息 dict {name}
CLI:
  python3 vm_config.py             # 打印生效配置 (JSON), 便于排查
"""

import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG_PATH = os.path.join(HERE, "..", "assets", "vm_config.yaml")

# --------------------------------------------------------------------------
# 内置默认值 (与 vm_config.yaml 一致; YAML 文件缺失/字段缺失时兜底)
# --------------------------------------------------------------------------
DEFAULTS = {
    "mode": "remote",
    "source": {
        "name": "openEuler 22.03 LTS SP4",
        "mirror_base": "https://repo.openeuler.com/openEuler-22.03-LTS-SP4/everything/aarch64/Packages/",
    },
    "target": {
        "name": "openEuler 24.03 LTS",
    },
    "ssh": {
        "host": "127.0.0.1",
        "port": 10023,
        "user": "root",
        "password": "Catpaw@123456",
        "key": "~/.ssh/id_ed25519_oe",
        "key_auth": True,
    },
    "vm": {
        "qemu_bin": "qemu-system-aarch64",
        "memory": "16G",
        "smp": 8,
        "machine": "virt",
        "cpu": "max",
        "bios": "/data/wbhz_chenjiahao/rpm_compatibility/QEMU_EFI.fd",
        "image": "/data/wbhz_chenjiahao/rpm_compatibility/openEuler-24.03-LTS-aarch64.qcow2",
        "vnc_display": 23,
        "serial_log": "/data/wbhz_chenjiahao/rpm_compatibility/vm_serial.log",
        "monitor_sock": "/data/wbhz_chenjiahao/rpm_compatibility/qemu-monitor.sock",
        "pid_file": "/data/wbhz_chenjiahao/rpm_compatibility/vm.pid",
        "extra_devices": [
            "virtio-gpu-pci",
            "nec-usb-xhci",
            "usb-kbd",
            "usb-tablet",
        ],
    },
    "mirror_base": "https://repo.openeuler.com/openEuler-22.03-LTS-SP4/everything/aarch64/Packages/",
}

# 环境变量 → 验证方式 的覆盖
_MODE_ENV_ALIASES = {
    "local_vm": "local_vm", "local": "local_vm", "vm": "local_vm",
    "remote": "remote", "remote_server": "remote", "server": "remote",
}

# 环境变量 → ssh 段字段 的覆盖映射
_ENV_OVERRIDES = {
    "OE_VM_HOST": "host",
    "OE_VM_PORT": "port",
    "OE_VM_USER": "user",
    "OE_VM_PASS": "password",
    "OE_VM_KEY": "key",
}

# OE_VM_KEY_AUTH 环境变量值 → bool 的映射
_KEY_AUTH_ENV_ALIASES = {
    "true": True, "yes": True, "1": True, "on": True,
    "false": False, "no": False, "0": False, "off": False,
}


# --------------------------------------------------------------------------
# YAML 子集解析器
# --------------------------------------------------------------------------
def _strip_comment(line):
    """去掉行内 '#' 注释 (引号内的 '#' 不算)。"""
    out = []
    quote = None
    for ch in line:
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
        else:
            if ch in ("'", '"'):
                quote = ch
                out.append(ch)
            elif ch == "#":
                break
            else:
                out.append(ch)
    return "".join(out).rstrip()


def _parse_scalar(s):
    """解析标量: 带引号字符串 / 整数 / bool / null / 裸字符串。

    对无法解析的输入 (未闭合引号、flow 语法) 显式抛错,
    由 load() 捕获后回退默认配置并告警, 避免静默解析出错误值。
    """
    s = s.strip()
    if s[:1] in ("[", "{"):
        raise ValueError("不支持 YAML flow 语法 ([...]/{...}): %r" % s)
    if s[:1] in ('"', "'"):
        q = s[0]
        if len(s) < 2 or s[-1] != q:
            raise ValueError("引号未闭合: %r" % s)
        if q == '"':
            return s[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        return s[1:-1].replace("''", "'")
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if s.lower() == "true":
        return True
    if s.lower() == "false":
        return False
    if s.lower() in ("null", "~", ""):
        return None
    return s


def _tokenize(text):
    """预处理: 去注释/空行/文档标记, 返回 [(indent, content), ...]。"""
    items = []
    for raw in text.splitlines():
        line = _strip_comment(raw)
        if not line.strip():
            continue
        if line.strip() in ("---", "..."):
            continue
        indent = len(line) - len(line.lstrip(" "))
        items.append((indent, line.strip()))
    return items


def _parse_block(items, i, indent):
    """解析一个块: 根据首行判断是 mapping 还是 list。"""
    if items[i][1] == "-" or items[i][1].startswith("- "):
        return _parse_list(items, i, indent)
    return _parse_map(items, i, indent)


def _parse_map(items, i, indent):
    out = {}
    while i < len(items):
        ind, content = items[i]
        if ind < indent:
            break
        if ind > indent:
            raise ValueError("错误的缩进 (第 %d 个 token 附近): %r" % (i, content))
        if content == "-" or content.startswith("- "):
            raise ValueError("mapping 中出现列表项 (第 %d 个 token): %r" % (i, content))
        key, sep, rest = content.partition(":")
        if not sep:
            raise ValueError("缺少冒号 (第 %d 个 token): %r" % (i, content))
        key = _parse_scalar(key)
        rest = rest.strip()
        if rest:
            out[key] = _parse_scalar(rest)
            i += 1
        else:
            # 值为空: 取下方更深缩进的嵌套块, 否则为 null
            if i + 1 < len(items) and items[i + 1][0] > indent:
                val, i = _parse_block(items, i + 1, items[i + 1][0])
                out[key] = val
            else:
                out[key] = None
                i += 1
    return out, i


def _parse_list(items, i, indent):
    out = []
    while i < len(items):
        ind, content = items[i]
        if ind < indent or not (content == "-" or content.startswith("- ")):
            break
        rest = content[1:].strip()
        if rest:
            out.append(_parse_scalar(rest))
            i += 1
        else:
            if i + 1 < len(items) and items[i + 1][0] > indent:
                val, i = _parse_block(items, i + 1, items[i + 1][0])
                out.append(val)
            else:
                out.append(None)
                i += 1
    return out, i


def parse_yaml(text):
    """解析 YAML 子集文本, 返回 dict/list。"""
    items = _tokenize(text)
    if not items:
        return {}
    obj, i = _parse_block(items, 0, items[0][0])
    if i != len(items):
        raise ValueError("存在无法解析的残留 token (第 %d 个起): %r" % (i, items[i][1]))
    return obj


def _deep_merge(base, override):
    """递归合并: override 的值覆盖 base, dict 深合并, 其余整体替换。"""
    if isinstance(base, dict) and isinstance(override, dict):
        out = dict(base)
        for k, v in override.items():
            out[k] = _deep_merge(base[k], v) if k in base else v
        return out
    return override


# --------------------------------------------------------------------------
# 公开接口
# --------------------------------------------------------------------------
def config_path():
    """生效的 YAML 配置文件路径 (OE_VM_CONFIG 可覆盖)。"""
    return os.environ.get("OE_VM_CONFIG") or DEFAULT_CONFIG_PATH


def mode(path=None):
    """返回验证方式: 'local_vm' (本机 QEMU 虚拟机) 或 'remote' (SSH 直连远端服务器)。

    优先级: 环境变量 OE_VM_MODE > yaml `mode` 字段 > 默认 remote。
    非法值告警并回退 remote。
    """
    raw = os.environ.get("OE_VM_MODE")
    if raw is None or str(raw).strip() == "":
        raw = (load(path).get("mode") or DEFAULTS["mode"])
    m = _MODE_ENV_ALIASES.get(str(raw).strip().lower())
    if m is None:
        print("[vm_config] 警告: 未知验证方式 %r (应为 local_vm/remote), 回退 remote"
              % raw, file=sys.stderr)
        return "remote"
    return m


def mode_label(path=None):
    """返回验证方式中文说明 (日志/报告用)。"""
    return ("本机 QEMU 虚拟机" if mode(path) == "local_vm"
            else "远端服务器 (SSH 直连)")


def target_desc(path=None):
    """返回验证目标描述串 (报告/日志用), 含 SSH 连接信息。

    例: '本机 QEMU 虚拟机 (ssh 127.0.0.1:10023)' /
        '远端服务器 (ssh root@10.0.0.8:22)'
    """
    ssh = ssh_config(path)
    desc = "ssh %s@%s:%s" % (ssh.get("user"), ssh.get("host"), ssh.get("port"))
    if mode(path) == "remote":
        return "远端服务器 (%s)" % desc
    return "本机 QEMU 虚拟机 (%s, hostfwd)" % desc


def load(path=None):
    """返回完整配置 dict: YAML 深合并 DEFAULTS (不含环境变量覆盖)。

    YAML 文件不存在时静默回退到 DEFAULTS, 保证 skill 在无配置文件时可用。
    """
    p = path or config_path()
    if os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = parse_yaml(f.read())
            if isinstance(data, dict):
                return _deep_merge(DEFAULTS, data)
            print("[vm_config] 警告: %s 顶层不是 mapping, 使用默认配置" % p,
                  file=sys.stderr)
        except (OSError, ValueError) as e:
            print("[vm_config] 警告: 解析 %s 失败 (%s), 使用默认配置" % (p, e),
                  file=sys.stderr)
    return dict(DEFAULTS)


def ssh_config(path=None):
    """返回 ssh 段配置 dict (已应用 OE_VM_* 环境变量覆盖)。"""
    cfg = dict(load(path).get("ssh") or {})
    # 应用 OE_VM_* 环境变量覆盖
    for env, key in _ENV_OVERRIDES.items():
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    if not cfg:
        cfg = dict(DEFAULTS["ssh"])
    # port 统一转字符串, 方便拼接 ssh -p
    cfg["port"] = str(cfg.get("port", DEFAULTS["ssh"]["port"]))
    # key_auth 默认 True (向后兼容)
    if "key_auth" not in cfg:
        cfg["key_auth"] = DEFAULTS["ssh"].get("key_auth", True)
    return cfg


def ssh_key_auth(path=None):
    """返回是否使用密钥认证 (remote 模式下生效)。

    优先级: 环境变量 OE_VM_KEY_AUTH > yaml ssh.key_auth > 默认 True。
    local_vm 模式始终返回 True (本机 VM 需要密钥认证以保证性能)。
    remote 模式下 key_auth=False 时跳过密钥安装, 每次用密码认证。
    """
    if mode(path) == "local_vm":
        return True  # local_vm 模式始终用密钥认证
    raw = os.environ.get("OE_VM_KEY_AUTH", "").strip().lower()
    if raw:
        val = _KEY_AUTH_ENV_ALIASES.get(raw)
        if val is not None:
            return val
        print("[vm_config] 警告: 未知 OE_VM_KEY_AUTH 值 %r (应为 true/false), 回退 true" % raw,
              file=sys.stderr)
        return True
    cfg = ssh_config(path)
    return cfg.get("key_auth", True)


def vm_config(path=None):
    """返回 vm 段 (QEMU 虚拟机) 配置 dict。"""
    cfg = load(path).get("vm")
    return dict(cfg) if isinstance(cfg, dict) else dict(DEFAULTS["vm"])


def source_os(path=None):
    """返回源 OS 信息 dict {name, mirror_base, local_dir}。"""
    cfg = load(path)
    src = cfg.get("source") or DEFAULTS["source"]
    return dict(src) if isinstance(src, dict) else dict(DEFAULTS["source"])


def local_dir(path=None):
    """返回本地 RPM 包目录 (source.local_dir, 供 verify_local_dir.py 使用)。

    未配置时返回 None (默认走仓库模式)。可用环境变量 OE_LOCAL_DIR 覆盖。
    """
    env = os.environ.get("OE_LOCAL_DIR") or ""
    if env.strip():
        return env.strip()
    return source_os(path).get("local_dir") or None


def target_os(path=None):
    """返回目标 OS 信息 dict {name}。"""
    cfg = load(path)
    tgt = cfg.get("target") or DEFAULTS["target"]
    return dict(tgt) if isinstance(tgt, dict) else dict(DEFAULTS["target"])


def mirror_base(path=None):
    """返回 RPM 源仓库 URL (优先 source.mirror_base, 其次顶层 mirror_base)。"""
    cfg = load(path)
    src = cfg.get("source") or {}
    mb = src.get("mirror_base") or cfg.get("mirror_base") or DEFAULTS["mirror_base"]
    return str(mb)


def source_desc(path=None):
    """返回 RPM 来源描述串 (报告/日志用)。

    本地目录模式 (source.local_dir / OE_LOCAL_DIR 已配置) 显示本地目录;
    否则显示源仓库 URL。
    """
    ld = local_dir(path)
    if ld:
        return "本地目录 %s" % ld
    return "源仓库 %s" % mirror_base(path)


def main():
    cfg = {
        "config_path": config_path(),
        "config_file_exists": os.path.isfile(config_path()),
        "mode": mode(),
        "mode_label": mode_label(),
        "target_desc": target_desc(),
        "source": source_os(),
        "target": target_os(),
        "ssh": ssh_config(),
        "ssh_key_auth": ssh_key_auth(),
        "vm": vm_config(),
        "mirror_base": mirror_base(),
        "local_dir": local_dir(),
    }
    print(json.dumps(cfg, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
