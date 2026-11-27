#!/usr/bin/env bash
# ══════════════════════════════════════════════════════════════════════
# Go 源码迁移环境部署脚本（鲲鹏 920B / aarch64 Linux）
#
# 依赖数据文件: scripts/env_dependencies.json（URL/版本/安装路径）
# Manifest 输出: $INSTALL_ROOT/manifest.json
# 多项目复用: manifest 中已有且版本匹配 → 跳过；否则重新获取。
#
# 用法：
#   bash env_provision.sh                          # 检查模式
#   bash env_provision.sh --install               # 部署缺失项
#   bash env_provision.sh --install --with-sudo   # 部署 + 输出 sudo 命令
# ══════════════════════════════════════════════════════════════════════
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DEPS_FILE="$SCRIPT_DIR/env_dependencies.json"
INSTALL_ROOT="${ENV_INSTALL_ROOT:-/opt/kunpeng-migration}"
WORK_DIR="${ENV_WORK_DIR:-$HOME/.cache/kunpeng-migration}"
MODE="check"
WITH_SUDO=0
PROJECT_ROOT="${ENV_PROJECT_ROOT:-.}"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --install) MODE="install"; shift ;;
        --with-sudo) WITH_SUDO=1; shift ;;
        --project-root) PROJECT_ROOT="$2"; shift 2 ;;
        --install-root) INSTALL_ROOT="$2"; shift 2 ;;
        --work-dir) WORK_DIR="$2"; shift 2 ;;
        *) echo "未知参数: $1"; exit 1 ;;
    esac
done
MANIFEST="$INSTALL_ROOT/manifest.json"
ARCH=$(uname -m)
GO_ARCH=$([[ "$ARCH" == "x86_64" ]] && echo "amd64" || echo "arm64")
IS_AARCH64=$([[ "$ARCH" == "aarch64" ]] && echo "yes" || echo "no")
DL_DIR="$WORK_DIR/downloads"
mkdir -p "$DL_DIR" "$INSTALL_ROOT"

R='\033[0;31m'; G='\033[0;32m'; Y='\033[0;33m'; C='\033[0;36m'; N='\033[0m'
ok()   { echo -e "  ${G}✓${N} $*"; }
fail() { echo -e "  ${R}✗${N} $*"; MISSING=$((MISSING+1)); }
skip() { echo -e "  ${Y}→${N} $*"; }
info() { echo -e "  ${C}$*${N}"; }
MISSING=0

# ── JSON 读取（通过 Python 解析 dependencies.json）──
dep() {
    python3 -c "
import json; d=json.load(open('$DEPS_FILE'))
t=d.get('tools',{}).get('$1',{})
print(t.get('$2',''))" 2>/dev/null
}
gval() {
    python3 -c "
import json; d=json.load(open('$DEPS_FILE'))
print(d.get('$1',''))" 2>/dev/null
}
pkg_key() {
    python3 -c "
import json; d=json.load(open('$DEPS_FILE'))
print(d.get('system_packages',{}).get('$1',{}).get('$2',''))" 2>/dev/null
}
pkg_when() {
    python3 -c "
import json; d=json.load(open('$DEPS_FILE'))
print(d.get('system_packages',{}).get('$1',{}).get('when',''))" 2>/dev/null
}
tool_when() {
    python3 -c "
import json; d=json.load(open('$DEPS_FILE'))
print(d.get('tools',{}).get('$1',{}).get('when',''))" 2>/dev/null
}
tool_source() {
    python3 -c "
import json; d=json.load(open('$DEPS_FILE'))
print(d.get('tools',{}).get('$1',{}).get('source',''))" 2>/dev/null
}
resolve_url() {
    python3 -c "
import json,os
d=json.load(open('$DEPS_FILE'))
arch={'x86_64':'amd64','aarch64':'arm64'}.get(os.uname().machine,os.uname().machine)
t=d['tools'].get('$1',{})
url=t.get('url','')
for k,v in [('go_mirror',d.get('go_mirror','')),('go_arch',arch),
            ('devkit_mirror',d.get('devkit_mirror','')),('install_root','$INSTALL_ROOT')]:
    url=url.replace('{'+k+'}',v)
print(url)" 2>/dev/null
}
resolve_flags() {
    python3 -c "
import json; d=json.load(open('$DEPS_FILE'))
flags=d.get('tools',{}).get('$1',{}).get('cmake_flags','')
print(flags.replace('{install_root}','$INSTALL_ROOT'))" 2>/dev/null
}

# ── 工具函数 ──
have_exe() { command -v "$1" &>/dev/null; }
go_ver() { "$1" version 2>/dev/null | grep -oP 'go\d+\.\d+(?:\.\d+)?' | head -1; }
is_go() { [[ -f "$1" ]] && [[ "$(go_ver "$1")" == "$2" ]]; }
dl() {
    local url="$1" dest="$2"
    if [[ -f "$dest" && -s "$dest" ]]; then ok "已有缓存 $(basename "$dest")"; return 0; fi
    echo "    下载 $(basename "$dest")..."
    wget -q "$url" -O "$dest" 2>/dev/null || curl -fsSL "$url" -o "$dest" 2>/dev/null
    [[ -f "$dest" && -s "$dest" ]]
}
untar() { tar -xzf "$1" -C "$2" 2>/dev/null; }
chmod_exe() { [[ -f "$1" ]] && chmod +x "$1"; }
manifest_set() {
    python3 - "$1" "$2" "${3:-}" "$MANIFEST" <<'PY'
import json,sys
key,path,ver,mf=sys.argv[1],sys.argv[2],sys.argv[3],sys.argv[4]
try: doc=json.load(open(mf))
except Exception: doc={}
doc["schema_version"]=1; doc[key]=path
if ver: doc[key+"_version"]=ver
json.dump(doc,open(mf,"w"),ensure_ascii=False,indent=2)
PY
}
run() { "$@" 2>&1 | tail -5; return ${PIPESTATUS[0]}; }

# ── 检测项目特征 ──
# 宿主 GOROOT 泄漏到自部署工具链会导致安装失败（实测：env -u GOROOT 重试才成功）
unset GOROOT
HAS_ASM=0; HAS_CGO=0; BUILD_SYS=""
if [[ -d "$PROJECT_ROOT" ]]; then
    find "$PROJECT_ROOT" -name "*.s" -not -path "*/.git/*" -type f | head -1 | grep -q . && HAS_ASM=1
# Sonic Native 探测：仅这类项目需要 asm2arm_tool（实测无 Sonic Native 项目白装 60-90 分钟 LLVM）
SONIC_NATIVE=0
grep -qs "sonic" "$PROJECT_ROOT/go.mod" "$PROJECT_ROOT/go.sum" 2>/dev/null && SONIC_NATIVE=1
grep -rqs --include="*.go" "bytedance/sonic" "$PROJECT_ROOT" 2>/dev/null && SONIC_NATIVE=1
    grep -rl 'import "C"' "$PROJECT_ROOT" --include="*.go" 2>/dev/null | head -1 | grep -q . && HAS_CGO=1
    [[ -f "$PROJECT_ROOT/go.mod" ]] && BUILD_SYS="go_mod"
    [[ -f "$PROJECT_ROOT/WORKSPACE" ]] && BUILD_SYS="bazel"
    [[ -f "$PROJECT_ROOT/BLADE_ROOT" ]] && BUILD_SYS="blade"
    [[ -z "$BUILD_SYS" && -f "$PROJECT_ROOT/Makefile" ]] && BUILD_SYS="make"
fi

# ── 头部 ──
echo "═══════════════════════════════════════════════════════════════════════"
echo "Go 源码迁移环境部署（$MODE 模式）"
echo "  安装路径: $INSTALL_ROOT"
echo "  架构: $ARCH ($GO_ARCH)  项目: $PROJECT_ROOT"
echo "  汇编=$HAS_ASM  CGO=$HAS_CGO  构建=$BUILD_SYS"
echo "═══════════════════════════════════════════════════════════════════════"

# ── 部署函数 ──

deploy_tarball() {
    local key="$1" url="$2"
    local subdir=$(dep "$key" install_subdir)
    local binary=$(dep "$key" binary)
    local dir="$INSTALL_ROOT/$subdir"
    local bin_path="$dir/$binary"
    if [[ -f "$bin_path" ]]; then
        ok "$key: $bin_path（已有安装）"
        manifest_set "$key" "$bin_path"
        return 0
    fi
    if [[ "$MODE" != "install" ]]; then
        fail "$key: 未安装（使用 --install 部署）"
        MISSING=$((MISSING+1)); return 1
    fi
    local tarball="$DL_DIR/$(basename "$url")"
    if dl "$url" "$tarball"; then
        untar "$tarball" "$INSTALL_ROOT"
        local extracted=$(tar -tzf "$tarball" | head -1 | cut -d/ -f1)
        if [[ -d "$INSTALL_ROOT/$extracted" && "$extracted" != "$subdir" && ! -d "$dir" ]]; then
            mv "$INSTALL_ROOT/$extracted" "$dir"
        fi
        if [[ -f "$bin_path" ]]; then
            chmod_exe "$bin_path"
            ok "$key: $bin_path（已安装）"
            manifest_set "$key" "$bin_path"
            return 0
        fi
    fi
    fail "$key: 安装失败"; MISSING=$((MISSING+1))
}

deploy_tarball_list() {
    local key="$1" pattern="$2" regex="$3"
    local subdir=$(dep "$key" install_subdir)
    local binary=$(dep "$key" binary)
    local dir="$INSTALL_ROOT/$subdir"
    local bin_path="$dir/$binary"
    if [[ -f "$bin_path" ]]; then
        ok "$key: $bin_path（已有安装）"
        manifest_set "$key" "$bin_path"; return 0
    fi
    for sd in /opt/kunpeng-devkit /usr/local/kunpeng-devkit; do
        local found=$(find "$sd" -name "$binary" -type f 2>/dev/null | head -1)
        if [[ -n "$found" && -x "$found" ]]; then
            ok "$key: $found（系统已有）"
            manifest_set "$key" "$found"; return 0
        fi
    done
    if [[ "$MODE" != "install" ]]; then
        fail "$key: 未安装（使用 --install 部署）"
        MISSING=$((MISSING+1)); return 1
    fi
    local latest=$(curl -fsSL --max-time 30 "$pattern" 2>/dev/null | grep -oP "$regex" | tail -1)
    if [[ -z "$latest" ]]; then
        fail "$key: 无法从镜像获取版本列表"; MISSING=$((MISSING+1)); return 1
    fi
    local url="$pattern$latest"
    local tarball="$DL_DIR/$latest"
    if dl "$url" "$tarball"; then
        mkdir -p "$dir"
        untar "$tarball" "$dir"
        local found=$(find "$dir" -name "$binary" -type f | head -1)
        if [[ -n "$found" ]]; then
            mv "$found" "$bin_path"; chmod_exe "$bin_path"
            ok "$key: $bin_path（已安装）"
            manifest_set "$key" "$bin_path"; return 0
        fi
    fi
    fail "$key: 安装失败"; MISSING=$((MISSING+1))
}

deploy_system() {
    local key="$1"
    local search_list=$(dep "$key" search)
    local hint=$(dep "$key" install_hint)
    local found=""
    IFS=', ' read -ra paths <<< "$search_list"
    for p in "${paths[@]}"; do
        p=$(echo "$p" | tr -d ' ')
        if [[ "$p" == *"*"* ]]; then
            for f in $p; do [[ -x "$f" ]] && found="$f" && break; done
        elif have_exe "$p"; then
            found=$(which "$p"); break
        elif [[ -x "$p" ]]; then found="$p"; break
        fi
        [[ -n "$found" ]] && break
    done
    if [[ -n "$found" ]]; then
        ok "$key: $found"
        manifest_set "$key" "$found"
    else
        fail "$key 未安装（$hint）"; MISSING=$((MISSING+1))
    fi
}

deploy_go_install() {
    local key="$1"
    local go_package=$(dep "$key" go_package)
    local subdir=$(dep "$key" install_subdir)
    local binary=$(dep "$key" binary)
    local dir="$INSTALL_ROOT/$subdir"
    local bin_path="$dir/$binary"
    if [[ -f "$bin_path" ]]; then
        ok "$key: $bin_path（已有安装）"
        manifest_set "$key" "$bin_path"; return 0
    fi
    if [[ "$MODE" != "install" ]]; then
        fail "$key: 未安装（使用 --install 部署）"
        MISSING=$((MISSING+1)); return 1
    fi
    local go_exe=""
    local cpg_subdir=$(dep "go_cpg" install_subdir)
    local cpg_binary=$(dep "go_cpg" binary)
    local cpg_bin="$INSTALL_ROOT/$cpg_subdir/$cpg_binary"
    if [[ -f "$cpg_bin" ]]; then go_exe="$cpg_bin"
    elif have_exe go; then go_exe=$(which go); fi
    if [[ -z "$go_exe" ]]; then
        fail "$key: 无可用 Go"; MISSING=$((MISSING+1)); return 1
    fi
    mkdir -p "$dir"
    info "go install $go_package..."
    GOPROXY=$(gval goproxy) GOTOOLCHAIN=local GOBIN="$dir" GOPATH="$dir/gopath" \
        "$go_exe" install "$go_package" && {
        ok "$key: $bin_path（已安装）"
        manifest_set "$key" "$bin_path"
    } || { fail "$key: go install 失败"; MISSING=$((MISSING+1)); }
}

deploy_git_build() {
    local key="$1"
    local git_url=$(dep "$key" git_url)
    local git_branch=$(dep "$key" git_branch)
    local git_sparse=$(dep "$key" git_sparse)
    local git_depth=$(dep "$key" git_depth)
    local cmake_subdir=$(dep "$key" cmake_source_subdir)
    local cmake_flags=$(resolve_flags "$key")
    local subdir=$(dep "$key" install_subdir)
    local binary=$(dep "$key" binary)
    local build_timeout=$(dep "$key" build_timeout)
    [[ -z "$build_timeout" ]] && build_timeout=1800

    local dir="$INSTALL_ROOT/$subdir"
    local bin_path="$dir/$binary"
    if [[ -f "$bin_path" ]]; then
        ok "$key: $bin_path（已有安装）"
        manifest_set "$key" "$bin_path"; return 0
    fi

    local depends_on=$(dep "$key" depends_on)
    if [[ -n "$depends_on" ]]; then
        local dep_subdir=$(dep "$depends_on" install_subdir)
        local dep_binary=$(dep "$depends_on" binary)
        local dep_bin="$INSTALL_ROOT/$dep_subdir/$dep_binary"
        if [[ ! -f "$dep_bin" ]]; then
            fail "$key: 前置依赖 $depends_on 未安装（先部署 $depends_on）"
            MISSING=$((MISSING+1)); return 1
        fi
        cmake_flags="$cmake_flags -DLLVM_DIR=$INSTALL_ROOT/$dep_subdir/lib/cmake/llvm"
    fi

    if [[ "$MODE" != "install" ]]; then
        fail "$key: 未安装（使用 --install 部署）"
        MISSING=$((MISSING+1)); return 1
    fi

    local src="$WORK_DIR/downloads/$(basename "$git_url" .git)"
    if [[ ! -d "$src/.git" ]]; then
        mkdir -p "$src"
        info "git clone $git_url (branch=$git_branch, depth=$git_depth)..."
        git init "$src"
        git -C "$src" remote add origin "$git_url"
        git -C "$src" fetch --depth="$git_depth" origin "$git_branch"
        git -C "$src" checkout --detach FETCH_HEAD
        info "$key commit: $(git -C "$src" rev-parse HEAD | head -c 12)"
    fi

    if [[ -n "$git_sparse" ]]; then
        git -C "$src" sparse-checkout init --cone 2>/dev/null || true
        git -C "$src" sparse-checkout set "$git_sparse" 2>/dev/null || true
    fi

    local cmake_src="$src/$cmake_subdir"
    if [[ ! -f "$cmake_src/CMakeLists.txt" ]]; then
        fail "$key: $cmake_src/CMakeLists.txt 不存在"; MISSING=$((MISSING+1)); return 1
    fi

    local build_dir="$WORK_DIR/build/$key"
    mkdir -p "$dir"
    info "cmake configure $key..."
    cmake -S "$cmake_src" -B "$build_dir" $cmake_flags
    info "cmake --build $key (可能需要较长时间)..."
    cmake --build "$build_dir" --parallel "${SONIC_BUILD_JOBS:-2}"
    info "cmake --install..."
    mkdir -p "$dir"
    # 对 LLVM：install prefix 设为 dir；对 asm2arm_tool：cp binary
    if [[ "$key" == "sonic_llvm19" ]]; then
        cmake --install "$build_dir" --prefix "$dir"
    else
        cp "$build_dir/$binary" "$bin_path" && chmod_exe "$bin_path"
    fi

    if [[ -f "$bin_path" ]]; then
        chmod_exe "$bin_path"
        ok "$key: $bin_path（已安装）"
        manifest_set "$key" "$bin_path"
    else
        fail "$key: 安装后 $bin_path 不存在"; MISSING=$((MISSING+1))
    fi
}


# git_build_sh 类型：clone → 运行仓库内置 build_tool.sh → 等构建完成 → 维护路径
deploy_git_build_sh() {
    local key="$1"
    local git_url=$(dep "$key" git_url)
    local git_sparse=$(dep "$key" git_sparse)
    local git_depth=$(dep "$key" git_depth)
    local build_script=$(dep "$key" build_script)
    local binary_search=$(dep "$key" binary_search)
    local subdir=$(dep "$key" install_subdir)
    local binary=$(dep "$key" binary)
    local build_timeout=$(dep "$key" build_timeout)
    [[ -z "$build_timeout" ]] && build_timeout=7200

    local dir="$INSTALL_ROOT/$subdir"
    local bin_path="$dir/$binary"
    if [[ -f "$bin_path" ]]; then
        ok "$key: $bin_path（已有安装）"
        manifest_set "$key" "$bin_path"; return 0
    fi

    if [[ "$MODE" != "install" ]]; then
        fail "$key: 未安装（使用 --install 部署）"
        MISSING=$((MISSING+1)); return 1
    fi

    # 前置检查：CMake ≥ 3.16、C++17 编译器
    for req in cmake g++; do
        if ! have_exe "$req"; then
            fail "$key: 前置依赖 $req 未安装"; MISSING=$((MISSING+1)); return 1
        fi
    done

    # git clone（sparse checkout）
    local src="$WORK_DIR/downloads/$(basename "$git_url" .git)"
    if [[ ! -d "$src/.git" ]]; then
        mkdir -p "$src"
        info "git sparse clone $git_url (sparse=$git_sparse, depth=$git_depth)..."
        git init "$src"
        git -C "$src" remote add origin "$git_url"
        git -C "$src" fetch --depth="$git_depth" origin HEAD
        git -C "$src" sparse-checkout init --cone
        git -C "$src" sparse-checkout set "$git_sparse"
        git -C "$src" checkout --detach FETCH_HEAD
        info "$key commit: $(git -C "$src" rev-parse HEAD | head -c 12)"
    fi

    # 运行仓库内置 build_tool.sh（内部处理 LLVM 下载/构建/安装 + asm2arm_tool 构建）
    local build_sh="$src/$build_script"
    if [[ ! -f "$build_sh" ]]; then
        fail "$key: $build_sh 不存在"; MISSING=$((MISSING+1)); return 1
    fi
    chmod_exe "$build_sh"
    info "运行 $build_sh（内部构建 LLVM + asm2arm_tool，可能需要 30-60 分钟）..."
    if ! bash "$build_sh"; then
        fail "$key: build_tool.sh 执行失败"; MISSING=$((MISSING+1)); return 1
    fi

    # 查找构建产物并复制到公共安装路径
    local built="$src/$binary_search"
    if [[ -f "$built" ]]; then
        mkdir -p "$dir"
        cp "$built" "$bin_path" && chmod_exe "$bin_path"
        ok "$key: $bin_path（已安装）"
        manifest_set "$key" "$bin_path"
        # 同时记录 LLVM 安装路径（build_tool.sh 内部构建）
        local llvm_install="$src/tools/asm2arm_tool/build/llvm-install"
        if [[ -d "$llvm_install" ]]; then
            manifest_set "sonic_llvm" "$llvm_install"
        fi
    else
        fail "$key: 构建产物 $built 不存在"; MISSING=$((MISSING+1))
    fi
}

# ── 主流程 ──

echo ""
echo "[基础工具]"
if have_exe python3; then
    PYV=$(python3 --version 2>&1 | grep -oP '\d+\.\d+')
    ok "Python $PYV"
else fail "Python 3 未安装"; MISSING=$((MISSING+1)); fi
if have_exe git; then ok "git"; manifest_set "git" "$(which git)"
else fail "git 未安装"; MISSING=$((MISSING+1)); fi
if [[ -d /dev/null ]]; then ok "/dev/null 正常"
else fail "/dev/null 异常"; MISSING=$((MISSING+1)); fi

echo ""
echo "[工具部署]"

# 逐工具从 dependencies.json 驱动
for key in go_cpg devkit encoder objdump gcc benchstat asm2arm_tool; do
    when=$(tool_when "$key")
    name=$(dep "$key" name)
    source=$(tool_source "$key")

    needed=0
    case "$when" in
        always)    needed=1 ;;
        has_asm)   [[ "$HAS_ASM" == "1" ]] && needed=1 ;;
        sonic_native) [[ "$SONIC_NATIVE" == "1" ]] && needed=1 ;;
        aarch64)   [[ "$IS_AARCH64" == "yes" ]] && needed=1 ;;
    esac
    if (( needed == 0 )); then
        skip "$name（当前环境不需要）"; continue
    fi

    ret=0
    case "$source" in
        tarball)
            url=$(resolve_url "$key")
            deploy_tarball "$key" "$url" || ret=1 ;;
        tarball_list)
            pattern=$(python3 -c "
import json; d=json.load(open('$DEPS_FILE'))
t=d['tools'].get('$key',{})
print(t.get('url_pattern','').replace('{devkit_mirror}',d.get('devkit_mirror','')))")
            regex=$(dep "$key" url_regex)
            deploy_tarball_list "$key" "$pattern" "$regex" || ret=1 ;;
        system)
            deploy_system "$key" || ret=1 ;;
        go_install)
            deploy_go_install "$key" || ret=1 ;;
        git_build)
            deploy_git_build "$key" || ret=1 ;;
        git_build_sh)
            deploy_git_build_sh "$key" || ret=1 ;;
        *) skip "$name（未知 source 类型: $source）" ;;
    esac
done

echo ""
echo "[系统包建议]"

for pkg_key in cmake gcc_cxx17 make ripgrep aarch64_cross; do
    when=$(pkg_when "$pkg_key")
    needed=0
    case "$when" in
        always) needed=1 ;;
        build_make) [[ "$BUILD_SYS" == "make" ]] && needed=1 ;;
        cgo_x86) [[ "$HAS_CGO" == "1" && "$ARCH" == "x86_64" ]] && needed=1 ;;
    esac
    if (( needed == 0 )); then continue; fi
    for mgr in yum apt; do
        pkgs=$(pkg_key "$pkg_key" "$mgr")
        if [[ -n "$pkgs" ]]; then
            if have_exe "$mgr"; then
                all_ok=1
                for p in $pkgs; do
                    case "$mgr" in
                        yum) rpm -q "$p" &>/dev/null || all_ok=0 ;;
                        apt) dpkg -s "$p" &>/dev/null || all_ok=0 ;;
                    esac
                done
                if (( all_ok == 1 )); then ok "$pkg_key: $pkgs（已安装）"
                else
                    info "$pkg_key 建议安装: $mgr install -y $pkgs"
                    if [[ "$WITH_SUDO" == "1" ]]; then
                        echo "  执行: sudo $mgr install -y $pkgs"
                    fi
                fi
            fi
            break
        fi
    done
done

echo ""
echo "═══════════════════════════════════════════════════════════════════════"

if [[ -f "$MANIFEST" ]]; then
    TOOL_COUNT=$(python3 -c "
import json; m=json.load(open('$MANIFEST'))
print(sum(1 for k,v in m.items() if k!='schema_version' and not k.endswith('_version'))" 2>/dev/null || echo "?")
    echo "Manifest: $MANIFEST（$TOOL_COUNT 个工具路径）"
    echo "Skill 脚本启动时自动读取此文件定位工具，无需每次传参。"
else
    echo "Manifest 未写入"
fi

if (( MISSING > 0 )); then
    echo ""
    echo -e "${R}共 $MISSING 项缺失或待安装。${N}"
    [[ "$MODE" == "check" ]] && echo "使用 --install 部署缺失项。"
else
    echo ""
    echo -e "${G}环境就绪，可以开始迁移。${N}"
fi
