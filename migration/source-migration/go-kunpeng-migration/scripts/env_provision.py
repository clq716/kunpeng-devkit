#!/usr/bin/env python3
"""Go 源码迁移环境部署脚本——预装全量依赖到公共路径。

多项目复用：所有工具安装在 --install-root（默认 /opt/kunpeng-migration/），
manifest.json 记录每个工具的路径和版本。同机器重复运行时：
  1. manifest 中已有且版本匹配 → 跳过下载/构建
  2. manifest 中不存在或版本不匹配 → 重新获取
Skill 脚本启动时读取 manifest 获取工具绝对路径，无需系统搜索。

用法：
  # 检查模式（不安装，报告缺失项）
  python3 env_provision.py --project-root /path/to/project

  # 部署模式（安装缺失项到公共路径）
  python3 env_provision.py --project-root /path/to/project --install

  # 全部手动安装（包含 sudo 命令）
  python3 env_provision.py --project-root /path/to/project --install --with-sudo
"""
import argparse, json, os, re, shutil, subprocess, sys, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from env_manifest import save, load, resolve

# ── 常量 ──
GO_MIRROR = "https://mirrors.aliyun.com/golang"
GOPROXY = "https://goproxy.cn,https://goproxy.io"
DEVKIT_MIRROR = "https://mirrors.huaweicloud.com/kunpeng/archive/DevKit/Packages/"
CPG_GO_VERSION = "go1.27.3"
SONIC_REPO = "https://gitcode.com/clq716/sonic.git"
SONIC_LLVM_REPO = "https://gitcode.com/clq716/llvm-project.git"
SONIC_LLVM_BRANCH = "hw_dev"
SONIC_LLVM_MAJOR = 19

# ── 状态追踪 ──
installed = {}   # manifest key → (path, version)
skipped = {}     # already present in install root
suggest = []     # (name, command) — needs sudo
failed = []      # (name, reason)
results = []     # (cat, name, status, detail, hint, key, path)

def record(cat, name, status, detail="", hint="", key=None, path=None):
    results.append((cat, name, status, detail, hint, key, path))

def run(cmd, cwd=None, timeout=600, env_extra=None, quiet=False):
    try:
        env = dict(os.environ)
        if env_extra: env.update(env_extra)
        r = subprocess.run(cmd if isinstance(cmd, list) else cmd.split(),
                          cwd=cwd, capture_output=True, text=True,
                          timeout=timeout, env=env)
        if not quiet and r.returncode != 0:
            print(f"    ! {r.stderr.strip()[:200]}" if r.stderr else "")
        return r.returncode == 0, (r.stdout or "").strip() or (r.stderr or "").strip()
    except Exception as e:
        return False, str(e)

def which(name):
    return shutil.which(name)

def go_version(exe):
    try:
        r = subprocess.run([exe, "version"], capture_output=True, text=True, timeout=30)
        m = re.match(r"go version (go\d+\.\d+(?:\.\d+)?)", r.stdout)
        return m.group(1) if m else None
    except Exception: return None

def version_key(v):
    d = re.findall(r"\d+", v or "")
    return tuple(int(x) for x in d[:3]) if len(d) >= 2 else (0, 0)

def detect_project(root_str):
    root = Path(root_str)
    info = {"has_asm": False, "has_cgo": False, "build": None,
            "go_version_required": None, "is_sonic": False}
    if not root.is_dir(): return info
    for f in root.rglob("*.s"):
        if ".git" not in f.parts: info["has_asm"] = True; break
    for f in root.rglob("*.go"):
        if ".git" in f.parts: continue
        try: info["has_cgo"] = info["has_cgo"] or 'import "C"' in f.read_text("utf-8")[:4096]
        except Exception: pass
        if info["has_cgo"]: break
    for marker, name in [("go.mod","go_mod"), ("WORKSPACE","bazel"), ("BLADE_ROOT","blade")]:
        if (root / marker).exists(): info["build"] = name; break
    if (root / "Makefile").exists() or (root / "ut.sh").exists():
        if not info["build"]: info["build"] = "make"
    if (root / "go.mod").exists():
        for ln in (root / "go.mod").read_text("utf-8").splitlines():
            if ln.startswith("go "): info["go_version_required"] = "go" + ln.split()[1]; break
    for f in root.rglob("*.go"):
        if ".git" in f.parts: continue
        try:
            if "sonic/loader" in f.read_text("utf-8")[:2048]: info["is_sonic"] = True; break
        except Exception: pass
    return info

def mkdir(path):
    path = Path(path)
    if path.exists() and not path.is_dir():
        raise RuntimeError(f"{path} exists but is not a directory")
    path.mkdir(parents=True, exist_ok=True)
    return path

def go_arch():
    """Go tarball uses amd64/arm64, not x86_64/aarch64."""
    return {"x86_64": "amd64", "aarch64": "arm64"}.get(os.uname().machine, os.uname().machine)

def download(url, dest):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        print(f"    已有缓存 {dest.name}，跳过下载"); return True
    print(f"    下载 {url.split('/')[-1]}...")
    try:
        urllib.request.urlretrieve(url, dest)
        return True
    except Exception as e:
        print(f"    ✗ 下载失败: {e}")
        return False

def extract(tarball, dest_dir):
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    ok, _ = run(["tar", "-xzf", str(tarball), "-C", str(dest_dir)])
    return ok

# ── Go 1.27.3（CPG 提取器）──
def provision_go_cpg(args):
    name, key = f"Go {CPG_GO_VERSION}", "go_cpg"
    install_dir = Path(args.install_root) / CPG_GO_VERSION
    binary = install_dir / "bin" / "go"

    # 1. 已安装在公共路径？
    if binary.is_file():
        v = go_version(str(binary))
        if v == CPG_GO_VERSION:
            record("CPG 提取器", name, "OK", f"已有安装 {binary}", key=key, path=str(binary)); return
        else:
            print(f"    ! 已有安装但版本不匹配（{v}），重新下载")
            shutil.rmtree(install_dir, ignore_errors=True)

    # 2. 系统 go 恰好是 1.27.3？
    sys_go = which("go")
    if sys_go and go_version(sys_go) == CPG_GO_VERSION:
        record("CPG 提取器", name, "OK", f"系统 go 即为 {CPG_GO_VERSION}: {sys_go}", key=key, path=sys_go); return

    # 3. 下载 tarball 并安装
    arch = go_arch()
    url = f"{GO_MIRROR}/{CPG_GO_VERSION}.linux-{arch}.tar.gz"
    print(f"    下载 {url.split('/')[-1]}...")
    if not download(url, Path(args.work_dir) / "downloads" / f"{CPG_GO_VERSION}.linux-{arch}.tar.gz"):
        record("CPG 提取器", name, "FAILED", "下载失败", key=key); return
    tarball = Path(args.work_dir) / "downloads" / f"{CPG_GO_VERSION}.linux-{arch}.tar.gz"
    extract_dir = install_dir.parent
    if not extract(tarball, extract_dir):
        record("CPG 提取器", name, "FAILED", "解压失败", key=key); return
    # tarball 解压后目录名是 "go"，需要重命名为 go1.27.3
    extracted = extract_dir / "go"
    if extracted.is_dir() and install_dir != extracted:
        shutil.move(str(extracted), str(install_dir))

    v = go_version(str(binary)) if binary.is_file() else None
    if v == CPG_GO_VERSION:
        record("CPG 提取器", name, "OK", f"已安装 {binary}", key=key, path=str(binary))
    else:
        record("CPG 提取器", name, "FAILED", f"安装后版本不匹配: {v}", key=key)

# ── DevKit CLI ──
def provision_devkit(args):
    name, key = "DevKit CLI", "devkit"
    install_dir = Path(args.install_root) / "devkit"
    binary = install_dir / "devkit"

    if binary.is_file():
        ok, out = run([str(binary), "--version"])
        if ok:
            record("DevKit", name, "OK", f"已有安装 {binary}: {out}", key=key, path=str(binary)); return
        else:
            shutil.rmtree(install_dir, ignore_errors=True)

    # 镜像目录列表获取最新版本链接
    print(f"    从 {DEVKIT_MIRROR} 获取最新版本...")
    # DevKit CLI 仅 aarch64 可运行；x86 环境跳过
    if os.uname().machine != "aarch64":
        record("DevKit", name, "SKIPPED", "非 aarch64 环境跳过", key=key); return

    # 尝试列出镜像目录找到最新 tarball
    ok, out = run(["curl", "-fsSL", DEVKIT_MIRROR])
    tarball_name = None
    if ok:
        for m in re.finditer(r'(DevKit-CLI-[\d.]+[^"]*-Linux-Kunpeng\.tar\.gz)', out):
            tarball_name = m.group(1)  # 最后一个 = 最新
    if not tarball_name:
        record("DevKit", name, "FAILED", "无法从镜像获取版本列表", key=key); return

    url = DEVKIT_MIRROR + tarball_name
    print(f"    下载 {tarball_name}...")
    if not download(url, Path(args.work_dir) / "downloads" / tarball_name):
        record("DevKit", name, "FAILED", "下载失败", key=key); return
    tarball = Path(args.work_dir) / "downloads" / tarball_name
    if not extract(tarball, install_dir):
        record("DevKit", name, "FAILED", "解压失败", key=key); return

    found = next((f for f in install_dir.rglob("devkit") if f.is_file()), None)
    if found:
        # 移动 devkit 到顶层
        shutil.move(str(found), str(binary))
        chmod(binary)
        ok, out = run([str(binary), "--version"])
        record("DevKit", name, "OK" if ok else "FAILED", f"{binary}: {out}", key=key,
               path=str(binary) if ok else None)
    else:
        record("DevKit", name, "FAILED", "解压后未找到 devkit 可执行文件", key=key)

def chmod(path):
    if path and Path(path).is_file():
        Path(path).chmod(0o755)

# ── benchstat ──
def provision_benchstat(args):
    name, key = "benchstat", "benchstat"
    install_dir = Path(args.install_root) / "benchstat"
    binary = install_dir / "benchstat"

    if binary.is_file():
        record("性能", name, "OK", f"已有安装 {binary}", key=key, path=str(binary)); return

    # 尝试 go install
    go_exe = resolve("go_cpg", args.install_root) or which("go")
    if not go_exe:
        record("性能", name, "FAILED", "无可用 Go，无法 go install", key=key); return
    target_dir = install_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    gopath = target_dir / "gopath"
    gopath.mkdir(exist_ok=True)
    env = dict(os.environ, GOPATH=str(gopath), GOPROXY=GOPROXY, GOBIN=str(target_dir),
               GOTOOLCHAIN="local")
    cmd = [go_exe, "install", "golang.org/x/perf/cmd/benchstat@latest"]
    print(f"    go install golang.org/x/perf/cmd/benchstat@latest...")
    if binary.is_file():
        shutil.move(str(binary), str(binary))  # no-op, just ensure path
    ok, out = run(cmd, env_extra=env, timeout=300)
    # go install 输出到 GOBIN
    if binary.is_file():
        record("性能", name, "OK", f"已安装 {binary}", key=key, path=str(binary))
    else:
        record("性能", name, "FAILED", f"go install 失败: {out[:200]}", key=key)

# ── 自定义 LLVM19（asm2arm_tool 前置）──
def provision_llvm19(args):
    name = f"自定义 LLVM{SONIC_LLVM_MAJOR}（asm2arm_tool 前置）"
    install_root = Path(args.install_root) / f"llvm-{SONIC_LLVM_MAJOR}"
    clang_bin = install_root / "bin" / "clang"
    lld_lib = install_root / "lib" / "liblldELF.a"

    if clang_bin.is_file():
        ok, out = run([str(clang_bin), "--version"])
        record("Sonic Native", name, "OK" if ok else "FAILED", f"已有安装 {clang_bin}",
               key="sonic_clang", path=str(clang_bin) if ok else None)
        return

    # 前置检查
    cmake = which("cmake")
    if not cmake:
        record("Sonic Native", name, "FAILED", "CMake 未安装（apt install cmake）"); return
    ok, out = run([cmake, "--version"])
    m = re.search(r"(\d+)\.(\d+)", out)
    if not m or int(m.group(1)) < 3 or (int(m.group(1)) == 3 and int(m.group(2)) < 16):
        record("Sonic Native", name, "FAILED", f"CMake 版本不足 3.16: {out.splitlines()[0] if out else '?'}"); return

    src = Path(args.work_dir) / "downloads" / "sonic-llvm"
    build = Path(args.work_dir) / "build" / "sonic-llvm"

    # clone（浅层，仅一次）
    if not (src / ".git").exists():
        src.mkdir(parents=True, exist_ok=True)
        print(f"    git clone {SONIC_LLVM_REPO} (branch={SONIC_LLVM_BRANCH}, depth=1)...")
        run(["git", "init", str(src)])
        run(["git", "-C", str(src), "remote", "add", "origin", SONIC_LLVM_REPO])
        ok, _ = run(["git", "-C", str(src), "fetch", "--depth=1", "origin", SONIC_LLVM_BRANCH], timeout=3600)
        if not ok:
            record("Sonic Native", name, "FAILED", "git fetch 失败"); return
        run(["git", "-C", str(src), "checkout", "--detach", "FETCH_HEAD"])
        commit = run(["git", "-C", str(src), "rev-parse", "HEAD"])[1][:12]
        print(f"    LLVM commit: {commit}")

    # cmake configure + build + install
    print(f"    cmake configure LLVM{SONIC_LLVM_MAJOR} (clang + lld)...")
    run(["cmake", "-S", str(src / "llvm"), "-B", str(build),
         "-DCMAKE_BUILD_TYPE=Release",
         f"-DCMAKE_INSTALL_PREFIX={install_root}",
         "-DLLVM_ENABLE_PROJECTS=clang;lld",
         "-DLLVM_ABI_BREAKING_CHECKS=FORCE_OFF"])

    jobs = os.environ.get("SONIC_BUILD_JOBS", "2")
    print(f"    cmake --build (jobs={jobs}, 可能需要 20-60 分钟)...")
    ok, _ = run(["cmake", "--build", str(build), "--parallel", jobs], timeout=7200)
    if not ok:
        record("Sonic Native", name, "FAILED", "LLVM 编译失败"); return

    ok, _ = run(["cmake", "--install", str(build)], timeout=600)
    if not ok:
        record("Sonic Native", name, "FAILED", "LLVM install 失败"); return

    if clang_bin.is_file():
        record("Sonic Native", name, "OK", f"已安装 {clang_bin}",
               key="sonic_clang", path=str(install_root))
    else:
        record("Sonic Native", name, "FAILED", f"安装后 {clang_bin} 不存在")

# ── asm2arm_tool ──
def provision_asm2arm(args):
    name = "asm2arm_tool"
    install_root = Path(args.install_root) / "sonic-asm2arm"
    binary = install_root / "asm2arm_tool"

    if binary.is_file():
        ok, _ = run([str(binary), "--help"])
        if ok:
            record("Sonic Native", name, "OK", f"已有安装 {binary}", key="asm2arm_tool", path=str(binary)); return
        else:
            print(f"    ! 已有 {binary} 但无法运行，重新构建")
            shutil.rmtree(install_root, ignore_errors=True)

    # 前置：LLVM19 已安装
    llvm_dir = Path(args.install_root) / f"llvm-{SONIC_LLVM_MAJOR}"
    llvm_cmake = llvm_dir / "lib" / "cmake" / "llvm"
    if not llvm_cmake.is_dir():
        record("Sonic Native", name, "FAILED", f"前置 LLVM{SONIC_LLVM_MAJOR} 未安装（先运行 LLVM 部署）"); return

    src = Path(args.work_dir) / "downloads" / "clq716-sonic"
    build = Path(args.work_dir) / "build" / "sonic-asm2arm"

    # clone（sparse checkout）
    if not (src / ".git").exists():
        src.mkdir(parents=True, exist_ok=True)
        print(f"    git sparse clone {SONIC_REPO} (tools/asm2arm_tool only)...")
        run(["git", "init", str(src)])
        run(["git", "-C", str(src), "remote", "add", "origin", SONIC_REPO])
        ok, _ = run(["git", "-C", str(src), "fetch", "--depth=1", "origin", "HEAD"], timeout=600)
        if not ok:
            record("Sonic Native", name, "FAILED", "git fetch 失败"); return
        run(["git", "-C", str(src), "sparse-checkout", "init", "--cone"])
        run(["git", "-C", str(src), "sparse-checkout", "set", "tools/asm2arm_tool"])
        run(["git", "-C", str(src), "checkout", "--detach", "FETCH_HEAD"])
        commit = run(["git", "-C", str(src), "rev-parse", "HEAD"])[1][:12]
        print(f"    Sonic commit: {commit}")

    tool_dir = src / "tools" / "asm2arm_tool"
    if not (tool_dir / "src" / "CMakeLists.txt").is_file():
        record("Sonic Native", name, "FAILED", f"tools/asm2arm_tool/src/CMakeLists.txt 不存在"); return

    print(f"    cmake configure asm2arm_tool...")
    run(["cmake", "-S", str(tool_dir / "src"), "-B", str(build),
         "-DCMAKE_BUILD_TYPE=Release",
         f"-DLLVM_DIR={llvm_dir / 'lib' / 'cmake' / 'llvm'}"])

    jobs = os.environ.get("SONIC_BUILD_JOBS", "2")
    print(f"    cmake --build asm2arm_tool...")
    ok, _ = run(["cmake", "--build", str(build), "--parallel", jobs], timeout=1200)
    if not ok:
        record("Sonic Native", name, "FAILED", "asm2arm_tool 编译失败"); return

    # 安装二进制到公共路径
    built = build / "asm2arm_tool"
    if built.is_file():
        install_root.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(built), str(binary))
        chmod(binary)
        ok, _ = run([str(binary), "--help"])
        record("Sonic Native", name, "OK" if ok else "FAILED", f"{binary}",
               key="asm2arm_tool", path=str(binary) if ok else None)
    else:
        record("Sonic Native", name, "FAILED", f"构建产物 {built} 不存在")

# ── 系统包建议 ──
def suggest_system_packages(args, proj):
    arch = os.uname().machine
    apt_cmd = "apt-get install" if shutil.which("apt-get") else "yum install"
    pkgs = []
    if not which("cmake"):
        pkgs.append("cmake")
    if proj.get("has_cgo") and arch == "x86_64":
        pkgs += ["gcc-aarch64-linux-gnu", "g++-aarch64-linux-gnu"]
    if proj.get("has_asm") and not which("rg"):
        pkgs.append("ripgrep")
    if not which("make") and (Path(args.project_root) / "Makefile").exists():
        pkgs.append("make")
    if pkgs:
        cmd = f"{apt_cmd} -y {' '.join(sorted(set(pkgs)))}"
        suggest.append(("系统依赖包", cmd))

# ── 主流程 ──
def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project-root", default=os.getcwd())
    parser.add_argument("--install-root", default="/opt/kunpeng-migration",
                        help="公共安装路径（默认 /opt/kunpeng-migration）")
    parser.add_argument("--work-dir", default=str(Path.home() / ".cache" / "kunpeng-migration"),
                        help="临时下载/构建目录")
    parser.add_argument("--install", action="store_true", help="安装缺失的软件到公共路径")
    parser.add_argument("--with-sudo", action="store_true", help="输出 sudo 安装命令")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    args.project_root = str(Path(args.project_root).resolve())
    args.work_dir = str(Path(args.work_dir).resolve())
    Path(args.install_root).mkdir(parents=True, exist_ok=True)

    proj = detect_project(args.project_root)

    if args.json:
        pass  # JSON mode below

    # ── 检查已有安装 ──
    # 先读已有 manifest，已记录且文件存在的直接复用
    existing = load(args.install_root)

    # ── 部署 ──
    if args.install:
        print("=" * 70)
        print("Go 源码迁移环境部署")
        print(f"安装路径: {args.install_root}")
        print(f"项目: {args.project_root}")
        print(f"项目特征: 汇编={proj['has_asm']}  CGO={proj['has_cgo']}  "
              f"构建={proj['build']}  Sonic={proj['is_sonic']}")
        print("=" * 70)

        # Tier 1: tarball
        provision_go_cpg(args)
        if os.uname().machine == "aarch64":
            provision_devkit(args)
        if proj.get("has_asm"):
            provision_benchstat(args)

        # Tier 2: build from source
        if proj.get("is_sonic"):
            provision_llvm19(args)
            provision_asm2arm(args)

        # 系统包建议
        suggest_system_packages(args, proj)

    else:
        # 检查模式：只报告
        print("检查模式（使用 --install 安装缺失项）")
        # 对每项检查公共路径 + 系统
        provision_go_cpg(args)
        if os.uname().machine == "aarch64":
            provision_devkit(args)
        if proj.get("has_asm"):
            provision_benchstat(args)
        if proj.get("is_sonic"):
            llvm_dir = Path(args.install_root) / f"llvm-{SONIC_LLVM_MAJOR}"
            if (llvm_dir / "bin" / "clang").is_file():
                record("Sonic Native", f"LLVM{SONIC_LLVM_MAJOR}", "OK", "已有安装")
            else:
                record("Sonic Native", f"LLVM{SONIC_LLVM_MAJOR}", "MISSING",
                       f"{llvm_dir} 不存在（使用 --install 构建）")
            if (Path(args.install_root) / "sonic-asm2arm" / "asm2arm_tool").is_file():
                record("Sonic Native", "asm2arm_tool", "OK", "已有安装")
            else:
                record("Sonic Native", "asm2arm_tool", "MISSING",
                       "未安装（使用 --install 构建）")
        suggest_system_packages(args, proj)

    # ── 写 manifest ──
    tools = {}
    for cat, name, status, detail, hint, key, path in results:
        if key and path and status in ("OK",):
            tools[key] = path

    # 同时写到公共路径和 WORK_DIR
    m1 = save(tools, work_dir=args.install_root)
    m2 = save(tools, work_dir=args.work_dir)

    if args.json:
        print(json.dumps([{"category": c, "name": n, "status": s, "detail": d}
                          for c,n,s,d,_,_,_ in results], ensure_ascii=False, indent=2))
        return

    # ── 人读输出 ──
    print(f"\n{'=' * 70}")
    print(f"部署结果: {len(results)} 项")
    for cat, name, status, detail, hint, _, _ in results:
        icon = {"OK": "✓", "MISSING": "✗", "FAILED": "✗", "SKIPPED": "→"}.get(status, "?")
        print(f"  {icon} [{cat}] {name}: {detail}")
    print(f"\nManifest: {m1}")
    print(f"  也写入: {m2}")
    print(f"  记录了 {len(tools)} 个工具路径")

    if suggest:
        print(f"\n需要 sudo 安装的系统包：")
        for name, cmd in suggest:
            print(f"  {cmd}")

    missing = [r for r in results if r[2] in ("MISSING", "FAILED")]
    if missing and not args.install:
        print(f"\n{len(missing)} 项缺失。使用 --install 部署到 {args.install_root}。")
    elif missing and args.install:
        print(f"\n{len(missing)} 项部署失败，请检查上方错误信息。")
    else:
        print(f"\n环境就绪。Skill 脚本自动读取 {m1} 中的工具路径。")

if __name__ == "__main__":
    main()
