#!/usr/bin/env python3
"""Static preflight & dependency profiler for Fortran migration (Stage 1 & Stage 2)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from host_tool_discovery import discover_host  # noqa: E402
from migration_workspace import EXCLUDED_DIRS  # noqa: E402

FIXED_EXTS = {".f", ".for", ".ftn", ".f77"}
FREE_EXTS = {".f90", ".f95", ".f03", ".f08", ".f18"}
FORTRAN_EXTS = FIXED_EXTS | FREE_EXTS | {".fpp", ".inc"}
C_EXTS = {".c", ".h", ".cpp", ".cc", ".cxx", ".hpp", ".hxx"}


def _is_fixed_suffix(path: Path) -> bool:
    return path.suffix.lower() in FIXED_EXTS


def _scan_text_traits(raw: bytes) -> Dict[str, Any]:
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    has_crlf = b"\r\n" in raw
    has_lf_only = b"\n" in raw.replace(b"\r\n", b"")
    encoding = "utf-8"
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        try:
            raw.decode("gb18030")
            encoding = "gbk"
        except UnicodeDecodeError:
            encoding = "latin1_or_unknown"
    if has_bom:
        encoding = "utf-8-bom"
    eol = "mixed" if (has_crlf and has_lf_only) else ("crlf" if has_crlf else "lf")
    return {"encoding": encoding, "eol": eol, "has_bom": has_bom}


def _walk_project(project_root: Path) -> Dict[str, Any]:
    fortran_files: List[Dict[str, Any]] = []
    c_files: List[str] = []
    build_files: List[str] = []
    windows_artifacts: List[str] = []
    test_dirs: List[str] = []
    ref_candidates: List[str] = []

    signals = {
        "ifort_directives": 0,
        "windows_modules": 0,
        "mkl_refs": 0,
        "mkl_exclusive_apis": 0,
        "mpi_refs": 0,
        "openmp_refs": 0,
        "fftw_refs": 0,
        "hdf5_refs": 0,
        "netcdf_refs": 0,
        "lapack_blas_refs": 0,
        "real10_refs": 0,
        "recl_direct_refs": 0,
        "pointer_type_refs": 0,
    }
    enc_counts: Dict[str, int] = {}
    eol_counts: Dict[str, int] = {}
    fixed_count = 0
    free_count = 0

    for root, dirs, files in os.walk(project_root):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_DIRS and not d.startswith("."))
        rel_dir = Path(root).relative_to(project_root)
        low_parts = [p.lower() for p in rel_dir.parts]
        if any(p in ("test", "tests", "testsuite", "verification", "validation") for p in low_parts):
            d_str = rel_dir.as_posix()
            if d_str not in test_dirs:
                test_dirs.append(d_str)

        for fname in sorted(files):
            fpath = Path(root) / fname
            rel = fpath.relative_to(project_root).as_posix()
            low_name = fname.lower()
            suf = fpath.suffix.lower()

            if low_name in ("cmakelists.txt", "makefile", "gnumakefile", "meson.build", "fpm.toml", "configure.ac", "configure") or low_name.endswith((".mk", ".cmake")):
                build_files.append(rel)
            if suf in (".vfproj", ".sln", ".vcxproj", ".bat", ".cmd", ".ps1"):
                windows_artifacts.append(rel)
            if any(k in low_name for k in ("reference", "expected", "baseline", "golden")) and suf in (".txt", ".csv", ".dat", ".out", ".ref", ".json"):
                ref_candidates.append(rel)

            is_fortran = suf in FORTRAN_EXTS
            is_c = suf in C_EXTS
            is_build = rel in build_files or suf in (".vfproj", ".bat", ".cmd")
            if not (is_fortran or is_c or is_build):
                continue

            try:
                raw = fpath.read_bytes()
            except OSError:
                continue

            traits = _scan_text_traits(raw)
            enc_counts[traits["encoding"]] = enc_counts.get(traits["encoding"], 0) + 1
            eol_counts[traits["eol"]] = eol_counts.get(traits["eol"], 0) + 1

            text = raw.decode("utf-8", errors="ignore")
            low = text.lower()

            if is_fortran:
                form = "fixed" if _is_fixed_suffix(fpath) else "free"
                if form == "fixed":
                    fixed_count += 1
                elif suf in FREE_EXTS:
                    free_count += 1
                fortran_files.append({
                    "path": rel,
                    "form": form,
                    "lines": len(text.splitlines()),
                    "encoding": traits["encoding"],
                    "eol": traits["eol"],
                })
                if re.search(r"^\s*[!cC*]\s*DEC\$", text, re.MULTILINE | re.IGNORECASE):
                    signals["ifort_directives"] += 1
                if re.search(r"\buse\s+(ifport|ifwin|dflib|dfport|kernel32)\b", low):
                    signals["windows_modules"] += 1
                if re.search(r"\b(real\s*\*\s*10|complex\s*\*\s*20)\b", low):
                    signals["real10_refs"] += 1
                if re.search(r"\bopen\s*\([^\n]*(?:\brecl\s*=|\baccess\s*=\s*['\"]direct['\"])", low):
                    signals["recl_direct_refs"] += 1
                if re.search(r"\bpointer\b.*::", low):
                    signals["pointer_type_refs"] += 1
            elif is_c:
                c_files.append(rel)

            if re.search(r"\bmkl_|libmkl|onemkl|qmkl\b", low):
                signals["mkl_refs"] += 1
            if re.search(r"\b(dfti|pardiso|mkl_sparse_|vslnewstream)\b", low):
                signals["mkl_exclusive_apis"] += 1
            if re.search(r"\b(mpif\.h|use\s+mpi\b|use\s+mpi_f08\b|mpi_init)\b", low):
                signals["mpi_refs"] += 1
            if re.search(r"!\$omp\b|fopenmp|qopenmp", low):
                signals["openmp_refs"] += 1
            if "fftw3" in low or "fftw_" in low:
                signals["fftw_refs"] += 1
            if "hdf5" in low or "use hdf5" in low:
                signals["hdf5_refs"] += 1
            if "netcdf" in low or "nf90_" in low:
                signals["netcdf_refs"] += 1
            if re.search(r"\b(dgemm|sgemm|dgetrf|dgesv|lapack|blas)\b", low):
                signals["lapack_blas_refs"] += 1

    # Infer profiles
    if windows_artifacts or signals["windows_modules"] > 0 or eol_counts.get("crlf", 0) > 0 or enc_counts.get("gbk", 0) > 0:
        src_os = "windows"
    else:
        src_os = "linux"

    if signals["ifort_directives"] > 0 or signals["windows_modules"] > 0 or signals["mkl_refs"] > 0 or any(w.endswith(".vfproj") for w in windows_artifacts):
        src_compiler = "intel"
    else:
        src_compiler = "unknown"

    if fixed_count and free_count:
        form_kind = "mixed"
    elif fixed_count:
        form_kind = "fixed"
    else:
        form_kind = "free"

    routes = ["baseline"]
    if src_os == "windows":
        routes.append("windows-source")
    if c_files:
        routes.append("c-interop")
        routes.append("cpp-delegation")
    if signals["mpi_refs"] > 0:
        routes.append("mpi")
    if signals["mkl_refs"] > 0 or signals["lapack_blas_refs"] > 0:
        routes.append("math-kml")

    if ref_candidates:
        rec_verify = "L3_numeric"
    elif test_dirs:
        rec_verify = "L2_test"
    else:
        rec_verify = "L1_build"

    return {
        "fortran_files": fortran_files,
        "fortran_count": len(fortran_files),
        "c_files": c_files,
        "build_files": build_files,
        "windows_artifacts": windows_artifacts,
        "test_dirs": test_dirs,
        "ref_candidates": ref_candidates,
        "encoding_summary": enc_counts,
        "eol_summary": eol_counts,
        "signals": signals,
        "profiles_inferred": {
            "source": {
                "os": src_os,
                "compiler": src_compiler,
                "form": form_kind,
                "has_non_utf8": bool(enc_counts.get("gbk", 0) or enc_counts.get("utf-8-bom", 0) or enc_counts.get("latin1_or_unknown", 0)),
                "has_crlf": bool(eol_counts.get("crlf", 0) or eol_counts.get("mixed", 0)),
            },
            "target": {
                "compiler": "gfortran",
                "math_lib": "kml" if (signals["mkl_refs"] or signals["lapack_blas_refs"]) else "none",
                "mpi": "openmpi" if signals["mpi_refs"] else "none",
            },
            "verify": {
                "recommended_level": rec_verify,
            },
        },
        "involved_routes": routes,
    }


def _build_pending_items(host: Dict[str, Any], proj: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    s1: List[Dict[str, Any]] = []
    s2: List[Dict[str, Any]] = []
    tools = host.get("tools") or {}
    if not host.get("is_arm64"):
        s1.append({
            "id": "env_host_arch",
            "question": f"当前主机架构为 {host.get('os', {}).get('machine')}，非鲲鹏 aarch64。请确认执行模式：",
            "options": ["switch_host(切换到鲲鹏主机)", "static_only(仅做静态适配与规则扫描)"],
        })
    if not tools.get("gfortran") and not tools.get("bisheng_flang"):
        s1.append({
            "id": "env_fortran_compiler",
            "question": "本机未检测到 gfortran 或毕昇 flang。请确认编译器准备方式：",
            "options": ["install_gfortran(安装 gfortran)", "provide_bisheng(提供毕昇 flang 路径)", "abort(中止)"],
        })
    if proj["c_files"] and not host.get("cpp_migration_skill"):
        s1.append({
            "id": "env_cpp_skill",
            "question": "检测到独立 C/C++ 源码，但同级目录未安装 cpp-kunpeng-migration Skill。请确认处理方式：",
            "options": ["install_cpp_skill(安装同级 C/C++ Skill 后委托)", "skip_delegation(暂不委托 C/C++ 适配)", "abort(中止)"],
        })

    src_p = proj["profiles_inferred"]["source"]
    sigs = proj["signals"]
    s2.append({
        "id": "target_compiler",
        "question": "请选择目标 Fortran 编译器（默认推荐 gfortran）：",
        "options": ["gfortran", "bisheng_flang"],
    })
    if src_p["has_crlf"] or src_p["has_non_utf8"]:
        s2.append({
            "id": "dep_windows_prep",
            "question": "检测到 CRLF 换行、BOM 或非 UTF-8 编码。是否允许在工作副本内统一转为 LF + UTF-8？",
            "options": ["normalize_all(统一转 LF+UTF-8)", "manual_only(仅报告不自动转码)"],
        })
    if sigs["mkl_refs"] > 0:
        opts = ["kml(切换鲲鹏 KML)", "openblas_fftw(切换 OpenBLAS/FFTW3)"]
        if sigs["mkl_exclusive_apis"] > 0:
            opts.append("source_adapt_required(MKL 独有接口需源码改造)")
        s2.append({
            "id": "dep_math_backend",
            "question": f"检测到 MKL 引用（{sigs['mkl_refs']} 处，含独有接口 {sigs['mkl_exclusive_apis']} 处）。请选择目标数学库：",
            "options": opts,
        })
    if sigs["real10_refs"] > 0:
        s2.append({
            "id": "dep_real10_strategy",
            "question": "检测到 80-bit 扩展精度 REAL*10（ARM64 不支持）。请选择处理方案：",
            "options": ["upgrade_real16(升格 IEEE 128 位软浮点)", "downgrade_real8_with_signoff(确认容差后降为 REAL64)"],
        })
    if proj["c_files"]:
        s2.append({
            "id": "dep_cpp_delegation",
            "question": f"检测到 {len(proj['c_files'])} 个独立 C/C++ 源码/头文件。是否委托同级 cpp-kunpeng-migration 隔离适配并由本流程对接 Fortran/C ABI？",
            "options": ["delegate_cpp(委托 cpp-kunpeng-migration)", "skip_cpp(暂不处理 C/C++ 源码)"],
        })
    if sigs["recl_direct_refs"] > 0:
        s2.append({
            "id": "dep_recl_unit",
            "question": f"检测到 {sigs['recl_direct_refs']} 处直接访问文件 RECL 定义（ifort 默认 4 字节字 vs gfortran 默认 1 字节）。请确认原工程 RECL 单位约定：",
            "options": ["inquire_iolength(改写为 INQUIRE(IOLENGTH) 可移植实现)", "was_4byte_words(原为 4 字节字需换算)", "was_byterecl(原已按字节计数)"],
        })
    s2.append({
        "id": "verify_level",
        "question": f"请确认本轮验收目标等级（预检推荐 {proj['profiles_inferred']['verify']['recommended_level']}）：",
        "options": ["L1_build(仅构建验证)", "L2_test(构建+单元测试)", "L3_numeric(构建+测试+数值回归)"],
    })
    return s1, s2


def _render_pending_md(title: str, items: List[Dict[str, Any]]) -> str:
    lines = [f"# {title}", ""]
    if not items:
        lines.append("无待确认项")
        return "\n".join(lines) + "\n"
    for item in items:
        lines.append(f"- id: {item['id']}")
        lines.append(f"  question: {item['question']}")
        lines.append("  options:")
        for opt in item["options"]:
            lines.append(f"    - {opt}")
        lines.append("")
    return "\n".join(lines)


def _render_env_md(host: Dict[str, Any], proj: Dict[str, Any]) -> str:
    os_info = host.get("os") or {}
    tools = host.get("tools") or {}
    vers = host.get("versions") or {}
    lines = [
        "# 阶段 1 环境检测报告",
        "",
        f"- 主机架构: `{os_info.get('machine', 'unknown')}` (`is_arm64={host.get('is_arm64')}`)",
        f"- 操作系统: `{os_info.get('pretty_name', os_info.get('system', 'unknown'))}`",
        f"- 涉及路线: `{', '.join(proj.get('involved_routes') or [])}`",
        "",
        "## 工具链探测",
        "",
        "| 工具 | 路径 | 版本摘要 |",
        "| :--- | :--- | :--- |",
    ]
    for k in sorted(tools):
        lines.append(f"| `{k}` | `{tools[k] or '未安装'}` | {vers.get(k) or '—'} |")
    lines.extend(["", "详细待确认项见 `stage_1_pending_items.md`。", ""])
    return "\n".join(lines)


def _render_dep_md(proj_name: str, proj: Dict[str, Any], dep_analysis: Optional[Dict[str, Any]]) -> str:
    src = proj["profiles_inferred"]["source"]
    sigs = proj["signals"]
    lines = [
        f"# 阶段 2 依赖分析与静态画像报告（{proj_name}）",
        "",
        "## 一、源码静态画像",
        "",
        f"- Fortran 源文件数: {proj['fortran_count']}（格式倾向: `{src['form']}`）",
        f"- C/C++ 混编文件数: {len(proj['c_files'])}",
        f"- 构建文件: `{', '.join(proj['build_files'][:15]) or '未识别'}`",
        f"- Windows 工程/脚本残留: `{', '.join(proj['windows_artifacts'][:10]) or '无'}`",
        f"- 编码分布: `{json.dumps(proj['encoding_summary'], ensure_ascii=False)}`",
        f"- 换行分布: `{json.dumps(proj['eol_summary'], ensure_ascii=False)}`",
        "",
        "## 二、关键依赖与方言信号",
        "",
        "| 风险维度 | 命中文件数 | 说明 |",
        "| :--- | :--- | :--- |",
        f"| `!DEC$` 条件编译 | {sigs['ifort_directives']} | 需改写为标准 CPP |",
        f"| Windows 模块 (`IFPORT`/`IFWIN`/`DFLIB`) | {sigs['windows_modules']} | 需替换为 F2003/F2008 标准或垫片 |",
        f"| MKL 引用 / 独有 API | {sigs['mkl_refs']} / {sigs['mkl_exclusive_apis']} | BLAS/LAPACK 换 KML，DFTI/PARDISO 需改源码 |",
        f"| MPI / OpenMP | {sigs['mpi_refs']} / {sigs['openmp_refs']} | 遵循单编译器族重编原则 |",
        f"| FFTW / HDF5 / NetCDF | {sigs['fftw_refs']} / {sigs['hdf5_refs']} / {sigs['netcdf_refs']} | `.mod` 必须由目标编译器重新生成 |",
        f"| `REAL*10` 扩展精度 | {sigs['real10_refs']} | 阶段 3 决定升 128 位或确认降精度 |",
        f"| `RECL` 直接访问 / `POINTER` 数组语境 | {sigs['recl_direct_refs']} / {sigs['pointer_type_refs']} | 属隐含语义契约，需阶段 4/5 专项核对 |",
        "",
        "## 三、测试与参考基线盘点",
        "",
        f"- 测试目录候选: `{', '.join(proj['test_dirs']) or '未检测到'}`",
        f"- 参考输出候选: `{', '.join(proj['ref_candidates'][:10]) or '未检测到'}`",
        f"- 推荐验证等级: `{proj['profiles_inferred']['verify']['recommended_level']}`",
        "",
    ]
    if dep_analysis and dep_analysis.get("libraries"):
        lines.extend(["## 四、外部库审查结论", ""])
        for lib in dep_analysis["libraries"]:
            lines.append(f"- `{lib.get('name')}`: {lib.get('verdict')}（{lib.get('evidence', '')}）")
        lines.append("")
    lines.append("待确认项见 `stage_2_pending_items.md`，已确认切换见 `stage_2_switch_list.md`。")
    return "\n".join(lines) + "\n"


def _parse_confirmed(confirmed_path: Optional[Path], proj: Dict[str, Any]) -> str:
    if not confirmed_path or not confirmed_path.is_file():
        return "# 阶段 2 待切换依赖清单\n\n无命中免检记录的待切换依赖。\n"
    txt = confirmed_path.read_text(encoding="utf-8", errors="ignore")
    hits = []
    sigs = proj["signals"]
    for heading in re.findall(r"(?m)^##\s+(.+)$", txt):
        h = heading.strip()
        if h in ("已确认依赖记录", "示例"):
            continue
        low = h.lower()
        if ("mkl" in low and sigs["mkl_refs"]) or ("hdf5" in low and sigs["hdf5_refs"]) or ("netcdf" in low and sigs["netcdf_refs"]) or ("fftw" in low and sigs["fftw_refs"]):
            hits.append(h)
    if not hits:
        return "# 阶段 2 待切换依赖清单\n\n无命中免检记录的待切换依赖。\n"
    return "# 阶段 2 待切换依赖清单\n\n" + "\n".join(f"- {h}" for h in hits) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, help="Output preflight.json path")
    parser.add_argument("--from-json", type=Path, help="Reuse Stage 1 preflight.json in Stage 2")
    parser.add_argument("--stage-reports", choices=("1", "2", "all"), default="all")
    parser.add_argument("--confirmed", type=Path, help="Optional kunpeng_confirmed.md path")
    parser.add_argument("--dep-analysis", type=Path, help="Optional stage_2_analysis.json path")
    parser.add_argument("--manifest", type=Path, default=Path("/opt/kunpeng-migration/manifest.json"))
    args = parser.parse_args(argv)

    project_root = args.project_root.resolve()
    work_dir = args.work_dir.resolve()
    reports_dir = work_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    if args.from_json and args.from_json.is_file():
        doc = json.loads(args.from_json.read_text(encoding="utf-8"))
        host = doc["host"]
        proj = doc["project"]
    else:
        host = discover_host(args.manifest)
        proj = _walk_project(project_root)
        if proj["fortran_count"] == 0:
            doc = {
                "schema_version": 1,
                "status": "blocked_no_fortran_sources",
                "host": host,
                "project": proj,
                "routing": {"involved_routes": [], "confirmation_blockers": ["no_fortran_sources"]},
            }
            out_path = args.output or (reports_dir / "preflight.json")
            out_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps({"status": "no_fortran_sources", "output": str(out_path)}, ensure_ascii=False))
            return 2

    s1_pending, s2_pending = _build_pending_items(host, proj)
    blockers = [x["id"] for x in (s1_pending + s2_pending)]
    doc = {
        "schema_version": 1,
        "status": "ok",
        "project_name": project_root.name,
        "host": host,
        "project": proj,
        "routing": {
            "involved_routes": proj["involved_routes"],
            "confirmation_blockers": blockers,
        },
    }

    out_path = args.output or (reports_dir / "preflight.json")
    out_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.stage_reports in ("1", "all"):
        (reports_dir / "environment_check_report.md").write_text(_render_env_md(host, proj), encoding="utf-8")
        (reports_dir / "stage_1_pending_items.md").write_text(_render_pending_md("阶段 1 环境待确认项", s1_pending), encoding="utf-8")

    if args.stage_reports in ("2", "all"):
        dep_doc = None
        if args.dep_analysis and args.dep_analysis.is_file():
            dep_doc = json.loads(args.dep_analysis.read_text(encoding="utf-8"))
        (reports_dir / f"dependency_analysis_{project_root.name}.md").write_text(
            _render_dep_md(project_root.name, proj, dep_doc), encoding="utf-8"
        )
        (reports_dir / "stage_2_pending_items.md").write_text(_render_pending_md("阶段 2 依赖与画像待确认项", s2_pending), encoding="utf-8")
        (reports_dir / "stage_2_switch_list.md").write_text(_parse_confirmed(args.confirmed, proj), encoding="utf-8")

    print(json.dumps({
        "status": "ok",
        "fortran_count": proj["fortran_count"],
        "source_profile": proj["profiles_inferred"]["source"],
        "target_profile": proj["profiles_inferred"]["target"],
        "verify_level": proj["profiles_inferred"]["verify"]["recommended_level"],
        "stage_reports": args.stage_reports,
        "preflight_json": str(out_path),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
