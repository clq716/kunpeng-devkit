#!/usr/bin/env python3
"""Go 源码迁移预检脚本——调用 Skill 前一次性核对全部环境依赖。

检查所有工具和条件，--fix 尝试安装缺失项，并写 manifest 供 Skill 脚本
直接读取已装工具的绝对路径（跳过运行时搜索）。

用法：
  python3 env_preflight.py [--project-root DIR] [--fix] [--json] [--work-dir DIR]
"""
import argparse, json, os, re, shutil, subprocess, sys, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from env_manifest import save, load, resolve

GO_MIRROR = "https://mirrors.aliyun.com/golang"
GOPROXY = "https://goproxy.cn,https://goproxy.io"
DEVKIT_MIRROR = "https://mirrors.huaweicloud.com/kunpeng/archive/DevKit/Packages/"
CPG_GO_VERSION = "go1.27.3"

results = []  # (cat, name, status, detail, hint, manifest_key, manifest_path)

def record(cat, name, ok, detail="", hint="", key=None, path=None):
    st = "OK" if ok else "MISSING"
    results.append((cat, name, st, detail, hint, key, path))
    return ok

def which(name):
    return shutil.which(name)

def run(cmd, **kw):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30, **kw)
        return r.returncode == 0, (r.stdout or r.stderr).strip()
    except Exception as e:
        return False, str(e)

def go_version(path=None):
    exe = path or "go"
    ok, out = run([exe, "version"])
    if not ok: return None
    m = re.match(r"go version (go\d+\.\d+(?:\.\d+)?)", out)
    return m.group(1) if m else None

def version_key(v):
    d = re.findall(r"\d+", v or "")
    return tuple(int(x) for x in d[:3]) if len(d) >= 2 else (0, 0)

def detect_project(args):
    """Detect project features from file inventory (no content reading)."""
    root = Path(args.project_root) if args.project_root else None
    info = {"has_asm": False, "has_cgo": False, "build": None,
            "go_version_required": None, "is_sonic": False}
    if not root or not root.is_dir(): return info

    for f in root.rglob("*.s"):
        if ".git" not in f.parts: info["has_asm"] = True; break
    for f in root.rglob("*.go"):
        if ".git" in f.parts: continue
        try: info["has_cgo"] = info["has_cgo"] or 'import "C"' in f.read_text("utf-8")[:4096]
        except Exception: pass
        if info["has_cgo"]: break
    for marker, name in [("go.mod","go_mod"), ("WORKSPACE","bazel"),
                         ("BLADE_ROOT","blade"), ("Makefile","make")]:
        if (root / marker).exists(): info["build"] = name; break
    if (root / "go.mod").exists():
        for ln in (root / "go.mod").read_text("utf-8").splitlines():
            if ln.startswith("go "): info["go_version_required"] = "go" + ln.split()[1]; break
    for f in root.rglob("*.go"):
        if ".git" in f.parts: continue
        try:
            if "sonic/loader" in f.read_text("utf-8")[:2048]: info["is_sonic"] = True; break
        except Exception: pass
    return info

# ── 检查函数 ──
def check_basics(args, proj):
    py = sys.version_info
    record("基础", "Python ≥ 3.9", py >= (3, 9), f"当前 {py.major}.{py.minor}.{py.micro}")
    git = which("git")
    record("基础", "git", bool(git), git or "apt install git", key="git", path=git)
    dn = os.path.exists("/dev/null") and os.path.isdir("/dev/null")
    if not dn:
        try:
            open("/dev/null","w").close(); dn = True
        except Exception: dn = False
    record("基础", "/dev/null 可写", dn,
           "正常" if dn else "异常：mknod /dev/null c 1 3 && chmod 666 /dev/null")
    record("基础", "goproxy.cn 可达", _check_url("https://goproxy.cn"))
    record("基础", "Go 镜像可达", _check_url(GO_MIRROR))

def _check_url(url):
    try:
        urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=10)
        return True
    except Exception: return False

def check_go(args, proj):
    exe = which("go")
    ver = go_version(exe) if exe else None
    req = proj.get("go_version_required")
    if exe and ver:
        ok = req is None or version_key(ver) >= version_key(req)
        record("Go 工具链", "项目 Go 版本", ok, f"当前 {ver}，需要 ≥ {req}" if req else f"当前 {ver}",
               key="go", path=exe)
    else:
        record("Go 工具链", "项目 Go 版本", False, "PATH 上未找到 go",
               f"wget {GO_MIRROR}/{req or 'go1.21.5'}.linux-arm64.tar.gz" if req else "安装 Go")

    if proj.get("has_asm"):
        cpg_go = _find_cpg_go(args)
        record("Go 工具链", f"CPG 提取器 {CPG_GO_VERSION}", bool(cpg_go), cpg_go or
               f"wget {GO_MIRROR}/{CPG_GO_VERSION}.linux-arm64.tar.gz && tar -C {args.work_dir}/build -xzf",
               key="go_cpg", path=cpg_go)
        bs = which("benchstat")
        record("Go 工具链", "benchstat", bool(bs),
               bs or f"GOPROXY={GOPROXY} go install golang.org/x/perf/cmd/benchstat@latest",
               key="benchstat", path=bs)
    else:
        record("Go 工具链", f"CPG 提取器 {CPG_GO_VERSION}", True, "项目无 .s 文件，不需要")

def _find_cpg_go(args):
    for base in [Path(args.work_dir), Path("/usr/local/go"), Path("/opt/go-1.27.3")]:
        for sub in ("bin/go", "go/bin/go"):
            c = base / sub
            if c.is_file() and go_version(str(c)) == CPG_GO_VERSION:
                return str(c)
    exe = which("go")
    if exe and go_version(exe) == CPG_GO_VERSION: return exe
    return None

def check_encoder(args, proj):
    if not proj.get("has_asm"):
        record("编码工具", "llvm-mc / clang", True, "项目无 .s 文件，不需要")
        record("编码工具", "objdump", True, "项目无 .s 文件，不需要")
        record("编码工具", "gcc", True, "项目无 .s 文件，不需要")
        return
    enc = which("llvm-mc") or which("clang")
    record("编码工具", "llvm-mc 或 clang", bool(enc), enc or "apt install clang",
           key="encoder", path=enc)
    od = which("objdump")
    record("编码工具", "objdump", bool(od), od or "apt install binutils",
           key="objdump", path=od)
    gcc = which("gcc")
    record("编码工具", "gcc", bool(gcc), gcc or "apt install gcc",
           key="gcc", path=gcc)

def check_devkit(args, proj):
    if os.uname().machine != "aarch64":
        record("DevKit", "DevKit CLI", True, "非 aarch64，跳过")
        return
    exe = which("devkit")
    if not exe:
        for base in ("/opt/kunpeng-devkit", "/usr/local/kunpeng-devkit"):
            for f in Path(base).rglob("devkit") if Path(base).is_dir() else []:
                if f.is_file() and os.access(f, os.X_OK): exe = str(f); break
            if exe: break
    record("DevKit", "DevKit CLI", bool(exe), exe or
           f"wget {DEVKIT_MIRROR}<版本>/DevKit-CLI-*-Linux-Kunpeng.tar.gz",
           key="devkit", path=exe)

def check_disk(args):
    try:
        st = os.statvfs(args.project_root or ".")
        free = (st.f_bavail * st.f_frsize) / (1024**3)
        record("磁盘", "可用空间 ≥ 1 GB", free >= 1.0, f"{free:.1f} GB")
    except Exception as e:
        record("磁盘", "可用空间", False, str(e))

def check_sve(args):
    if os.uname().machine != "aarch64":
        record("SVE", "CPU 特性", True, "非 aarch64"); return
    try:
        cpu = Path("/proc/cpuinfo").read_text()
        sve = bool(re.search(r"\bsve\b", cpu))
        sve2 = bool(re.search(r"\bsve2\b", cpu))
        record("SVE", "CPU 特性", True,
               "SVE 支持" + ("（含 SVE2）" if sve2 else "") if sve else "不支持 SVE（NEON only）")
    except Exception as e:
        record("SVE", "CPU 特性", False, str(e))

def check_conditional(args, proj):
    arch = os.uname().machine
    if proj.get("has_cgo") and arch == "x86_64":
        cc = which("aarch64-linux-gnu-gcc")
        record("CGO 交叉编译", "aarch64-linux-gnu-gcc", bool(cc),
               cc or "apt install gcc-aarch64-linux-gnu g++-aarch64-linux-gnu",
               key="cgo_cc", path=cc)
    if proj.get("build") == "make":
        mk = which("make")
        record("构建系统", "make", bool(mk), mk or "apt install make", key="make", path=mk)
    if proj.get("build") == "bazel":
        bz = which("bazel")
        record("构建系统", "bazel", bool(bz), bz or "见 build-tools-reference.md",
               key="bazel", path=bz)
    if proj.get("build") == "blade":
        bd = which("blade")
        record("构建系统", "blade", bool(bd), bd or "见 build-tools-reference.md",
               key="blade", path=bd)
    if proj.get("is_sonic"):
        cmake = which("cmake")
        v_ok = False
        if cmake:
            ok, out = run([cmake, "--version"])
            m = re.search(r"(\d+)\.(\d+)", out)
            v_ok = m and int(m.group(1)) >= 3 and int(m.group(2)) >= 16
        record("Sonic Native", "CMake ≥ 3.16", v_ok, cmake or "安装 CMake ≥ 3.16",
               key="cmake", path=cmake if v_ok else None)
        cpp_skill = Path(__file__).resolve().parent.parent / "cpp-kunpeng-migration"
        cpp_ok = cpp_skill.is_dir()
        record("Sonic Native", "cpp-kunpeng-migration Skill", cpp_ok,
               str(cpp_skill) if cpp_ok else "未找到，需安装到同级目录",
               key="cpp_skill_dir", path=str(cpp_skill) if cpp_ok else None)
    rg = which("rg")
    record("可选", "ripgrep（加速依赖分析）", bool(rg), rg or "apt install ripgrep", key="rg", path=rg)
    perf = which("perf")
    record("可选", "perf（性能归因）", bool(perf), perf or "apt install linux-tools-generic", key="perf", path=perf)

def try_fix(args, missing):
    for cat, name, _, _, hint, key, _ in missing:
        if not hint: continue
        print(f"  [准备] {name}...")
        if "go install" in hint:
            env = dict(os.environ, GOPROXY=GOPROXY)
            cmd = re.search(r"go install \S+", hint).group(0)
            ok, out = run(cmd.split(), env=env)
            print(f"    {'✓' if ok else '✗'} {out[:120]}")
        elif "wget" in hint and ".tar.gz" in hint:
            dl = Path(args.work_dir) / "downloads"; dl.mkdir(parents=True, exist_ok=True)
            url = re.search(r"(https?://\S+\.tar\.gz)", hint)
            if url:
                dest = dl / Path(url.group(1)).name
                ok, _ = run(["wget", "-q", url.group(1), "-O", str(dest)])
                print(f"    {'✓ 已下载' if ok else '✗'}: {dest}")
                if ok and ".tar.gz" in dest.name:
                    extract_dir = dl / dest.stem.replace(".tar", "")
                    extract_dir.mkdir(exist_ok=True)
                    run(["tar", "-xzf", str(dest), "-C", str(extract_dir)])
                    print(f"    已解压到 {extract_dir}")
        else:
            print(f"    需手动执行（需 sudo）：{hint[:150]}")

def build_manifest(args):
    """Write manifest with all discovered tool paths."""
    tools = {}
    for cat, name, status, detail, hint, key, path in results:
        if key and path and status == "OK":
            tools[key] = path
    manifest_path = save(tools, work_dir=args.work_dir)
    return manifest_path, tools

def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project-root", default=os.getcwd(), help="项目源码根目录")
    parser.add_argument("--work-dir", default=str(Path.home() / ".cache" / "kunpeng-migration"),
                        help="工作目录（下载/manifest 存放处）")
    parser.add_argument("--fix", action="store_true", help="尝试安装缺失项并写 manifest")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args()
    args.project_root = str(Path(args.project_root).resolve())
    args.work_dir = str(Path(args.work_dir).resolve())

    proj = detect_project(args)
    check_basics(args, proj)
    check_go(args, proj)
    check_encoder(args, proj)
    check_devkit(args, proj)
    check_disk(args)
    check_sve(args)
    check_conditional(args, proj)

    if args.json:
        print(json.dumps([{"category": c, "name": n, "status": s, "detail": d, "hint": h}
                          for c,n,s,d,h,_,_ in results], ensure_ascii=False, indent=2))
        return

    print("=" * 70)
    print("Go 源码迁移预检报告")
    print(f"项目: {args.project_root}")
    print(f"工作目录: {args.work_dir}")
    print(f"项目特征: 汇编={proj.get('has_asm')}  CGO={proj.get('has_cgo')}  "
          f"构建系统={proj.get('build') or '未知'}  Sonic={proj.get('is_sonic')}")
    print("=" * 70)

    current_cat = None; missing = []
    for cat, name, status, detail, hint, _, _ in results:
        if cat != current_cat:
            print(f"\n[{cat}]"); current_cat = cat
        icon = "✓" if status == "OK" else ("ℹ" if "不需要" in detail else "✗")
        print(f"  {icon} {name}: {detail}")
        if status != "OK" and hint: print(f"    → {hint}")
        if status == "MISSING": missing.append((cat, name, status, detail, hint, None, None))

    print(f"\n{'=' * 70}")
    ok = sum(1 for r in results if r[2] == "OK")
    na = sum(1 for r in results if "不需要" in r[3])
    miss = len(missing)
    print(f"总计 {len(results)} 项：✓ {ok}  ℹ {na}（不需要）  ✗ {miss}（缺失）")

    # 写 manifest（无论是否 --fix，只要检查通过就记录已发现的路径）
    manifest_path, tools = build_manifest(args)
    print(f"\nManifest 已写入: {manifest_path}")
    print(f"  记录了 {len(tools)} 个工具路径（Skill 脚本启动时自动读取，无需每次传参）")
    for k, v in sorted(tools.items()):
        print(f"  {k}: {v}")

    if miss:
        print(f"\n缺失 {miss} 项。使用 --fix 尝试自动安装；sudo 级命令请手动执行。")
        if args.fix:
            print("\n尝试自动安装：")
            try_fix(args, missing)
    else:
        print("\n环境就绪，可以开始迁移。")

if __name__ == "__main__":
    main()
