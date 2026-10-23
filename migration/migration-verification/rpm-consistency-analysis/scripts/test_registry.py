#!/usr/bin/env python3
"""测试用例注册表与跳过规则 (供 verify_all.py / remote_runner.py 使用)。

- SPECIFIC: 为"值得深度验证"的包手写的测试用例 (按包名 key)。其余包由
  remote_runner 依据 RPM 文件清单自动生成通用用例 (generic)。
- GROUPS: 多 RPM 一组一起安装/测试的目标 (如 gflags 需带 -devel 才有头文件与库)。
  遍历包列表时, 组主名命中则整组执行, 其余成员名标记"已被组覆盖"并跳过。
- should_skip(name, filename): 判定是否跳过 (源码包/调试包/核心系统类库包本身)。
  源码包和调试包无安装/功能测试意义, 跳过并在汇总报告中标注原因;
  核心系统包安装旧版本属于降级/冲突, 既无意义又有风险, 直接跳过。
  is_source_rpm(filename) / is_debuginfo(name): 供 gen_summary 分类跳过包使用。
- detect_core_deps(requires): 检测包的依赖中是否包含核心系统类库低版本依赖
  (如 python(abi)=3.9, libperl.so.5.34 等)。仅做检测提示, 不跳过 —
  目标 OS 仓库中的高版本系统库可能满足要求 (如 GLIBCXX 符号向下兼容),
  实际兼容性由 dnf install 在 VM 上验证。
- get_compat_install_pkgs(requires): 将检测到的核心类库依赖映射到目标 OS 仓库
  可安装的包名, 供 verify_all 在安装 RPM 前预装系统库 (高版本向下兼容低版本符号)。
- CORE_DEP_INSTALL_PKGS: 核心依赖模式 -> 目标 OS 安装包名映射表。
"""

import re

# --------------------------------------------------------------------------
# 跳过规则
# --------------------------------------------------------------------------
# 按文件名后缀/关键字跳过 (不算安装目标):
#   - 源码包 (.src.rpm): 不含可安装的二进制文件, 需用 rpmbuild --rebuild
#     编译后才能安装, 编译环境复杂且耗时, 跳过验证;
#   - 调试包 (debuginfo/debugsource): 仅含调试符号与源码文件, 安装到
#     /usr/lib/debug/, 不提供可执行功能, 无法做有意义的功能测试, 跳过验证。
# 这两类包在汇总报告中会列出并标注跳过原因。
SKIP_FILENAME = [".src.rpm"]
SKIP_NAME_KEYWORDS = ["debuginfo", "debugsource"]

# 核心系统类库: 安装旧版本会降级/冲突, 跳过 (按包名前缀匹配)
# 包括: 内核/引导、核心运行时(glibc/bash/systemd/dnf/rpm)、
#        编译器工具链(gcc/gcc-toolset/libgcc/libstdc++)、
#        语言解释器(python/perl)、加密库(openssl)、
#        核心系统库(libxcrypt/libselinux/elfutils/pam 等)
# 兼容 openEuler 等 OS 核心包前缀
SKIP_NAME_PREFIXES = [
    "kernel", "kernel-", "grub2", "grub2-", "bash", "bash-",
    "glibc", "glibc-", "systemd", "systemd-", "dnf", "dnf-",
    "rpm", "rpm-", "libgcc", "libgcc-", "libstdc++", "libstdc++-",
    "libgomp", "libatomic", "libitm", "libtsan", "libasan",
    "liblsan", "libubsan", "openssl-libs", "libxcrypt", "libselinux",
    "libsepol", "libsemanage", "elfutils-libelf", "elfutils-libs",
    "pam", "pam-", "shadow-utils", "coreutils", "util-linux",
    "ca-certificates", "setup", "filesystem", "basesystem",
    # openEuler 核心系统包: 定义 OS 版本/仓库/GPG 密钥, 降级会破坏系统标识
    "openEuler-release", "openEuler-repos", "openEuler-gpg-keys",
    "openEuler-rpm-config", "openEuler-indexhtml",
]

# 核心系统类库依赖模式 (子串匹配 requires 列表)
# 源版本的包若依赖以下版本的核心类库, 在目标 OS 上可能无法满足 (版本不匹配)。
# 但部分高版本系统库向下兼容 (如 GLIBCXX 符号), 因此不跳过, 仅做检测提示,
# 实际兼容性由 dnf install 在 VM 上验证。
CORE_DEP_PATTERNS = [
    # Python 3.9 ABI / 库 (openEuler 24.03 = 3.11/3.12)
    "python(abi) = 3.9", "libpython3.9", "python3.9dist",
    # Python 3.10 ABI / 库 (部分源 OS 为 3.10)
    "python(abi) = 3.10", "libpython3.10", "python3.10dist",
    # Perl 5.34 库 (目标 OS 通常 = 5.38+)
    "libperl.so.5.34", "MODULE_COMPAT_5.34",
    # GCC toolset-12 (版本锁定, 通常无法在目标 OS 安装)
    "gcc-toolset-12",
    # ISL 0.15 (目标 OS 通常提供更高版本)
    "libisl.so.15",
    # OpenSSL 1.0.x / 1.1.x (目标 OS 通常 = 3.x)
    "libcrypto.so.1.0.0", "libssl.so.1.0.0",
    "libcrypto.so.1.1", "libssl.so.1.1",
    # LLVM 低版本 (目标 OS 通常为更高版本)
    "libLLVM-12", "libLLVM-15",
    # systemd 版本锁定 (各目标版本不同)
    "libsystemd-shared-249", "systemd = 249", "systemd(aarch-64) = 249",
    "systemd-libs = 249", "systemd-pam = 249",
    "libsystemd-shared-252", "systemd = 252",
    # 内核版本锁定
    "kernel = 5.10", "kernel-tools = 5.10",
    "kernel = 6.6", "kernel-tools = 6.6",
    # libstdc++ 符号 (目标 OS gcc 向下兼容, 预装 libstdc++/libgcc)
    "GLIBCXX_3.4.29",
    # C++ 运行时 (目标 OS 向下兼容)
    "GLIBCXX_3.4", "CXXABI_1.3", "libstdc++.so.6", "libgcc_s.so.1",
]

# 核心系统类库依赖 -> 目标 OS 仓库中对应的安装包名
# 当源版本 RPM 依赖核心系统类库低版本时, 先从目标 OS 默认源安装这些高版本包,
# 以尽量满足依赖 (高版本系统库可能向下兼容低版本符号, 如 GLIBCXX_3.4.29)。
# kernel 版本锁定无法从仓库安装, 标记为空列表。
CORE_DEP_INSTALL_PKGS = {
    "python(abi) = 3.9": ["python3", "python3-libs"],
    "libpython3.9": ["python3-libs"],
    "python3.9dist": ["python3-setuptools", "python3-pip"],
    "python(abi) = 3.10": ["python3", "python3-libs"],
    "libpython3.10": ["python3-libs"],
    "python3.10dist": ["python3-setuptools", "python3-pip"],
    "libperl.so.5.34": ["perl-libs"],
    "MODULE_COMPAT_5.34": ["perl-libs"],
    "gcc-toolset-12": ["gcc", "gcc-c++", "cpp"],
    "libisl.so.15": ["isl"],
    "libcrypto.so.1.0.0": ["openssl-libs"],
    "libssl.so.1.0.0": ["openssl-libs"],
    "libcrypto.so.1.1": ["openssl-libs"],
    "libssl.so.1.1": ["openssl-libs"],
    "libLLVM-12": ["llvm-libs"],
    "libLLVM-15": ["llvm-libs"],
    "libsystemd-shared-249": ["systemd-libs"],
    "systemd = 249": ["systemd"],
    "systemd(aarch-64) = 249": ["systemd"],
    "systemd-libs = 249": ["systemd-libs"],
    "systemd-pam = 249": ["systemd"],
    "libsystemd-shared-252": ["systemd-libs"],
    "systemd = 252": ["systemd"],
    "kernel = 5.10": [],
    "kernel-tools = 5.10": ["kernel-tools"],
    "kernel = 6.6": [],
    "kernel-tools = 6.6": ["kernel-tools"],
    "GLIBCXX_3.4.29": ["libstdc++"],
    "GLIBCXX_3.4": ["libstdc++"],
    "CXXABI_1.3": ["libstdc++"],
    "libstdc++.so.6": ["libstdc++"],
    "libgcc_s.so.1": ["libgcc"],
}

# 细分跳过原因 (供报告引用)
SKIP_REASON_SOURCE = "源码包 (.src.rpm), 需 rpmbuild --rebuild 编译后才能安装, 跳过验证"
SKIP_REASON_DEBUGINFO = "调试符号包 (debuginfo/debugsource), 仅含调试文件无功能可测, 跳过验证"
SKIP_REASON_SYSTEM = "核心系统类库, 跳过以避免降级/冲突"
# 向后兼容: 旧代码可能引用 SKIP_REASON_DEBUG
SKIP_REASON_DEBUG = SKIP_REASON_DEBUGINFO


def is_source_rpm(filename):
    """判断 RPM 文件名是否为源码包 (.src.rpm)。"""
    return (filename or "").endswith(".src.rpm")


def is_debuginfo(name):
    """判断包名是否为 debuginfo/debugsource 包。"""
    nl = (name or "").lower()
    return "debuginfo" in nl or "debugsource" in nl


def _parse_name(filename):
    """从 RPM 文件名近似解析包名 (去掉 版本-release.arch.rpm)。"""
    m = re.match(r"^(.+?)-[0-9].*?\.(aarch64|noarch|x86_64)\.rpm$", filename)
    return m.group(1) if m else filename


def should_skip(name, filename):
    """返回 (skip: bool, reason: str)。

    判定是否跳过 (跳过的包在汇总报告中列出并标注原因):
      - 源码包 (.src.rpm): 需 rpmbuild --rebuild 编译后才能安装, 跳过验证;
      - 调试包 (debuginfo/debugsource): 仅含调试符号文件, 无功能可测, 跳过验证;
      - 核心系统类库 (gcc/glibc/python/perl/openssl 等, 按包名前缀匹配):
        旧版本安装到目标 OS 会降级/冲突, 跳过以避免破坏系统。
    """
    fn = filename or ""
    for suf in SKIP_FILENAME:
        if fn.endswith(suf):
            return True, SKIP_REASON_SOURCE
    nl = (name or "").lower()
    for kw in SKIP_NAME_KEYWORDS:
        if kw in nl:
            return True, SKIP_REASON_DEBUGINFO
    for p in SKIP_NAME_PREFIXES:
        if nl == p or nl.startswith(p):
            return True, SKIP_REASON_SYSTEM
    return False, ""


def detect_core_deps(requires):
    """检测包的依赖列表中是否包含核心系统类库低版本依赖。

    参数:
      requires: list[str], RPM 的 requires 列表 (来自 catalog.json 或 results_*.json)

    返回: list[(pattern, req_str)], 匹配到的 (核心依赖模式, 实际依赖字符串) 列表。
    空列表表示未检测到核心系统类库低版本依赖。

    注意: 检测到不代表包一定无法安装 — 目标 OS 仓库中的高版本系统库
    可能满足要求 (例如目标 OS 的 libstdc++ 向下兼容 GLIBCXX_3.4.29
    符号; 又如部分包的版本约束可被高版本满足)。检测仅用于信息提示,
    实际兼容性由 dnf install 在 VM 上验证, 与普通依赖处理方法一致。
    """
    if not requires:
        return []
    matched = []
    for req in requires:
        req_low = req.lower()
        for pat in CORE_DEP_PATTERNS:
            if pat.lower() in req_low:
                matched.append((pat, req[:100]))
                break  # 每个依赖只匹配第一个命中的模式
    return matched


def get_compat_install_pkgs(requires):
    """根据依赖列表, 返回需从目标 OS 默认源预装的系统库包名列表。

    检测 requires 中的核心系统类库依赖, 映射到目标 OS 仓库中的安装包名。
    用于在安装源版本 RPM 前预先安装系统库, 以尽量满足依赖。
    高版本系统库可能向下兼容低版本符号 (如目标 OS 的 libstdc++
    提供 GLIBCXX_3.4.29 及以下所有符号)。

    返回: list[str], 去重后的安装包名列表。
    """
    if not requires:
        return []
    pkgs = []
    seen = set()
    for req in requires:
        req_low = req.lower()
        for pat in CORE_DEP_PATTERNS:
            if pat.lower() in req_low:
                install_pkgs = CORE_DEP_INSTALL_PKGS.get(pat, [])
                for pkg in install_pkgs:
                    if pkg not in seen:
                        seen.add(pkg)
                        pkgs.append(pkg)
                break
    return pkgs


# --------------------------------------------------------------------------
# 多包分组: 组主名 -> 成员包名 (一起安装一起测; 其它成员在列表中出现时跳过)
# --------------------------------------------------------------------------
GROUPS = {
    # openresty 全家桶: 主程序依赖特定版本的私有库
    "openresty": ["openresty", "openresty-openssl", "openresty-pcre", "openresty-zlib"],
    # openresty-devel 也需要全部依赖
    "openresty-openssl-devel": ["openresty-openssl-devel", "openresty-openssl", "openresty-pcre", "openresty-zlib"],
    "openresty-pcre-devel": ["openresty-pcre-devel", "openresty-pcre", "openresty-openssl", "openresty-zlib"],
    "openresty-zlib-devel": ["openresty-zlib-devel", "openresty-zlib", "openresty-openssl", "openresty-pcre"],
    # gcc-toolset-12 链: binutils 需要 gold
    "gcc-toolset-12-binutils": ["gcc-toolset-12-binutils", "gcc-toolset-12-binutils-gold"],
    # anaconda 组件: 需要核心包一起安装
    "anaconda": ["anaconda", "anaconda-core", "anaconda-tui", "anaconda-dracut"],
    "anaconda-devel": ["anaconda-devel", "anaconda-core"],
}


def group_members(name):
    """若 name 是某组主名, 返回该组全部成员; 否则返回 None。"""
    if name in GROUPS:
        return GROUPS[name]
    return None


def covered_by_group(name):
    """若 name 是某组的非主成员, 返回主名; 否则 None。"""
    for main, members in GROUPS.items():
        if name != main and name in members:
            return main
    return None


# --------------------------------------------------------------------------
# 特定包测试用例 (按包名 key)。版本无关, 对任意版本的同名包都适用。
# 未列入的包由 remote_runner 用通用规则自动生成用例。
# --------------------------------------------------------------------------
SPECIFIC = {
}


def all_assets():
    """汇总所有 SPECIFIC 条目声明的 assets (供 verify_all 一次性上传)。"""
    out = []
    for v in SPECIFIC.values():
        for a in v.get("assets", []):
            if a not in out:
                out.append(a)
    return out
