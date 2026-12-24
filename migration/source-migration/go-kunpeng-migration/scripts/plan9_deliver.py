#!/usr/bin/env python3
"""阶段 4 单包交付：一条命令按固定顺序跑完提取、试跑、计划、接线、生成、差分、门禁、登记和检查点。

每一步都调用现有脚本，校验规则、回执和门禁不变。只有写 C、给出调用方证据、补 Go 侧分派需要停下来处理：输出的
`next` 逐项说明动作、文件和依据，处理后重跑同一条命令继续，输入没有变化的提取、试跑和已通过的差分直接沿用。

Go、Clang、构建条件与目录取自阶段 3 确认的 `reports/migration_state.json` 和 `reports/preflight.json`。
运行记录与各步日志在 `$WORK_DIR/build/deliver/<包>/`。

用法：
  python3 -B plan9_deliver.py run --work-dir "$WORK_DIR" [--package <包>] [--reference <入口>=<Go 函数>]...

退出码：0 本包已交付或没有待迁移的包，2 需要处理 `next`，3 差分达到失败上限，1 环境或输入错误。
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

sys.dont_write_bytecode = True
_SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPTS))

from script_common import (  # noqa: E402
    atomic_write_json, confirmed_asm_context, ensure_plan9_analyzer, extract_build_tags, hash_file_sha256, inspect_asm_header,
    load_json_dict, now_iso, scan_header_comments, slugify, to_legacy_build_tags,
)

ensure_plan9_analyzer()

from plan9_adopt import ALIAS_RULES, DEFAULT_MARCH, reference_arguments, target_asm_file  # noqa: E402
from asset_registry import default_assets_dir, load_registry, long_input_only, merged_variants  # noqa: E402
from plan9_api import evidence  # noqa: E402
from plan9_binding import registry_digest  # noqa: E402
from plan9_plan import _go_function, _march_features, _sites, digest_of, managed_assets  # noqa: E402

DOCS = "source-migration-scan/references/plan9"
CSRC = "build/csrc"
STEPS = ("analyze", "adopt", "draft", "wire", "ready", "generate", "build", "calibrate", "differential", "gate", "checkpoint", "register")
BASELINE_TAG = "noasmtest"
EXIT_CODES = {"delivered": 0, "idle": 0, "action-needed": 2, "stopped": 3, "error": 1}
TAIL = 1200
# 一次最多详细列出的入口数，其余只列名字，做完这批再给。
BATCH = 8
# 逐入口的步骤做到这个时间就先返回，避免被外层工具的超时打断；已完成的入口都有记录。
SOFT_SECONDS = 420
TRIAL_BATCH = 4
# 实测之前先用一个 NEON 向量的长度，`calibrate` 会换成实测值。
DEFAULT_CUTOFF = 16
GO_BUILD = "//go:build "
MISSING_BODY = "missing function body"
_AMD64_TERM = re.compile(r"\bamd64(?:\.v\d)?\b")
_UNDEFINED = re.compile(r"undefined: (\w+)")
# 计划里待核对字段的填写要求，按字段名取用。
CONFIRMATIONS = {
    "caller_evidence": "caller_evidence: the file:line showing that every caller passes separate or identical buffers",
    "guaranteed": "guaranteed: a condition every caller satisfies, such as `n <= len(p)`, and the file:line showing it",
    "boundary_differences": "boundary_differences: where the source assembly gives the kernel's result for extreme values, not the Go reference's",
    "ambiguous_constants": "ambiguous_constants: where the source assembly shows the constant the trial could not tell apart",
}
# 差分没有跑起来时的说明：预言机要的选项写在计划里，交付命令没有对应的参数。
DIFFERENTIAL_OPTIONS = (
    "the differential of this entry did not start: `go_oracle.py verify` rejected its arguments, so nothing was tested. An option the message asks for "
    "goes into this entry's `differential` in the plan under the option name without the dashes, for example "
    "`\"differential\": {\"numeric-type\": [\"<type>=[N]<element>\"]}`; then rerun. If the message is not about an option, report it to the user"
)


class Stop(Exception):
    """当前步骤需要处理后才能继续；`items` 就是输出的 `next`。"""

    def __init__(self, items: Sequence[Dict[str, Any]], status: str = "action-needed"):
        super().__init__(status)
        self.items, self.status = list(items), status


def action(name: str, detail: str, *, doc: str = "", **fields: Any) -> Dict[str, Any]:
    """一条待办；空字段不输出。"""
    item = {"action": name, "detail": detail, **fields, "doc": f"{DOCS}/{doc}" if doc else ""}
    return {key: value for key, value in item.items() if value not in ("", None, [], {})}


def shorten(output: str) -> str:
    """脚本输出里最有用的部分：有编译错误时取错误行，否则取末尾。"""
    errors = list(dict.fromkeys(line.strip() for line in output.splitlines() if "error:" in line))
    return "\n".join(errors[:8]) if errors else output.strip()[-TAIL:]


def grouped(items: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """同一动作、同一说明的待办合并成一条，各入口自己的字段放进 `entries`；入口多时分批给出。"""
    shared = ("action", "detail", "plan", "doc")
    groups: Dict[Tuple[Any, ...], List[Dict[str, Any]]] = {}
    for item in items:
        groups.setdefault(tuple(item.get(key) for key in shared), []).append(item)
    return [group[0] if len(group) == 1 else {
        **{key: value for key, value in zip(shared, common) if value},
        "entries": [{key: value for key, value in item.items() if key not in shared} for item in group[:BATCH]],
        **({"after_these": [item.get("entry") for item in group[BATCH:]]} if len(group) > BATCH else {}),
    } for common, group in groups.items()]


# ---------------------------------------------------------------- 构建约束

def constraint_of(text: str, gofmt: str) -> str:
    """文件头部的构建约束表达式，没有时返回空串；只有旧式 `// +build` 行时由 gofmt 换算。"""
    lines = extract_build_tags(text)
    if lines and not any(line.startswith(GO_BUILD) for line in lines):
        done = subprocess.run([gofmt], input="\n".join(lines) + "\n\npackage p\n", capture_output=True, text=True, timeout=30, check=True)
        lines = extract_build_tags(done.stdout)
    return next((line[len(GO_BUILD):].strip() for line in lines if line.startswith(GO_BUILD)), "")


def conjuncts(expression: str) -> List[str]:
    """按最外层的 `&&` 拆成各项；最外层含 `||` 时整体加括号作为一项。"""
    parts, depth = [""], 0
    for token in re.split(r"(&&|\|\||[()])", expression):
        depth += {"(": 1, ")": -1}.get(token, 0)
        if depth == 0 and token == "||":
            return [f"({expression})"]
        if depth == 0 and token == "&&":
            parts.append("")
        else:
            parts[-1] += token
    return [part.strip() for part in parts if part.strip()]


def target_constraint(sources: Iterable[str]) -> str:
    """由源端汇编的约束推出 ARM64 产物的约束：架构换成 arm64，其余条件保留，并支持 `noasmtest`。"""
    terms = ["arm64", *(term for source in sources for term in conjuncts(_AMD64_TERM.sub("arm64", source)))]
    # `arm64` 已成立，含它的平铺 `||` 组恒为真。
    kept = [term for term in dict.fromkeys(terms) if term != f"!{BASELINE_TAG}"
            and not (term.count("(") == 1 and "arm64" in term.strip("()").replace(" ", "").split("||"))]
    return " && ".join([*kept, f"!{BASELINE_TAG}"])


def exclude_target(text: str, target: str, gofmt: str) -> str:
    """让一个 Go 文件在目标约束成立时不参与构建：约束改为 `(原约束) && !(目标约束)`，对任意原约束都成立。

    原文件只写 `//go:build` 时说明项目不再支持旧工具链，不补 `// +build` 行；有些约束也没有等价的旧式写法。
    """
    current, known = constraint_of(text, gofmt), set(extract_build_tags(text))
    expression = " && ".join([*conjuncts(current), f"!({target})"])
    tags = f"{GO_BUILD}{expression}\n"
    if not known or any(line.startswith("// +build") for line in known):
        tags += f"// +build {to_legacy_build_tags(expression)}\n"
    lines = text.splitlines(keepends=True)
    placed = [index for index in range(len(scan_header_comments(text)[0])) if lines[index].strip() in known]
    if not placed:
        return tags + "\n" + text
    return "".join(tags if index == placed[0] else line for index, line in enumerate(lines) if index not in placed[1:])


# ---------------------------------------------------------------- 计划

def entry_name(row: Dict[str, Any]) -> str:
    return str((row.get("go_host") or {}).get("name") or row["symbol"]).lstrip("·")


def deliverable(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """须有 ARM64 实现的源函数；范围外、探测函数和冗余 x86 档位不在其中。"""
    return [row for row in rows if row.get("build_active") is not False and row.get("scope_status", "in-scope") == "in-scope"
            and row.get("variant_role") != "redundant-x86-tier"]


def is_adopted(entry: Dict[str, Any]) -> bool:
    return [region.get("source") for region in entry.get("regions") or []] == ["adopted-kernel"] and entry["regions"][0].get("region") == "function"


def local_name(name: str) -> str:
    """包内辅助函数的名字前缀，不新增导出符号。"""
    return name[0].lower() + name[1:]


def go_function_text(text: str, name: str) -> str:
    """Go 源码里带函数体的 `func name` 全文；没有时返回空串。"""
    found = _go_function(text, name)
    if not found:
        return ""
    start = sum(len(line) for line in text.splitlines(keepends=True)[:found["line"] - 1])
    start = text.index("func", start)
    return text[start:text.index(found["body"], text.index("{", start)) + len(found["body"]) + 1]


def imports_used(source: str, code: str) -> List[str]:
    """`source` 的导入里 `code` 用到的那几条，写成可直接放进文件的导入行。"""
    header = source[:next((match.start() for match in re.finditer(r"^(?:func|var|const|type)\b", source, re.M)), len(source))]
    listed = [(match[1] or "", match[2]) for match in re.finditer(r'^\s*(?:import\s+)?(?:([\w.]+)\s+)?"([^"]+)"', header, re.M)]
    return [f'import {alias + " " if alias else ""}"{path}"' for alias, path in listed
            if re.search(rf"\b{re.escape(alias or path.rsplit('/', 1)[-1])}\.", code)]


def length_expression(signature: str, parameter: str = "") -> Tuple[str, List[str], bool]:
    """按长度分派用的表达式、转发调用的实参和有无返回值。默认取第一个切片或字符串参数。"""
    from go_diff_matrix import describe

    shape = describe(signature)
    params = shape["params"]
    sized = [slot for slot in params if slot["kind"] in ("slice", "string")]
    chosen = next((slot for slot in params if slot["name"] == parameter), None) if parameter else next(iter(sized), None)
    if chosen is None or any(not re.fullmatch(r"[A-Za-z]\w*", slot["name"] or "") for slot in params):
        raise ValueError(f"cannot tell the input length of `{signature}`; name a slice, string or integer parameter with --cutoff <entry>=<parameter>:<length>")
    text = f"len({chosen['name']})" if chosen in sized else f"int({chosen['name']})"
    return text, [slot["name"] + ("..." if slot.get("variadic") else "") for slot in params], bool(shape["results"])


def draft_entry(rows: Sequence[Dict[str, Any]], package: str, march: str, registry: Dict[str, Any]) -> Dict[str, Any]:
    """没有认定内核的入口草稿：能从摘要得到的字段填好，理由、读取和检查留空，由写 C 的一方填写。

    留空字段通不过计划校验，草稿不放宽任何要求。同族同签名的源函数共用一个入口，区域用 `functions` 限定来源。
    区域内适用的受管原语列进 `overrides`：绑定它时删掉该项，不用时填写依据。
    """
    first = rows[0]
    name = entry_name(first)
    regions, features = [], _march_features(march)

    def overrides(row: Dict[str, Any], blocks: Iterable[str]) -> Dict[str, Any]:
        found = managed_assets(registry, row, set(blocks), features)
        return {"overrides": [{"asset": asset, "basis": "", "evidence": list(dict.fromkeys(anchors))[:2]} for asset, anchors in found.items()]} if found else {}

    for row in rows:
        loops = row.get("regions") or []
        inside = {block for loop in loops for block in loop["all_blocks"]}
        writes = [(item["instruction"], f"{item.get('through_param') or 'memory'} {item['width_bits'] // 8}B ({item['instruction']})")
                  for item in row["sinks"].get("state_writes") or []]
        writes += [(item["instruction"], f"result {item['result']} ({item['instruction']})") for item in row["sinks"].get("abi_returns") or []]
        scope = {"functions": [row["function_id"]]} if len(rows) > 1 else {}
        for loop in loops:
            regions.append({
                "id": loop["id"], "region": loop["id"], "source": "self-written", **scope,
                "evidence": [f"{block}/i0" for block in loop["all_blocks"]][:6], "reason": "", "reads": [],
                "writes": [text for at, text in writes if at.split("/")[0] in loop["all_blocks"]], "checks": [],
                **({"carried": loop["loop_carried"]} if loop.get("loop_carried") else {}), **overrides(row, loop["all_blocks"]),
            })
        outside = [text for at, text in writes if at.split("/")[0] not in inside]
        if outside or not loops:
            region = "body" if loops else "function"
            regions.append({"id": region, "region": region, "source": "self-written", **scope, "evidence": ["b000/i0"],
                            "reason": "", "reads": [], "writes": outside, "checks": [],
                            **overrides(row, {site["anchor"].split("/")[0] for site in _sites(row)} - inside)})
    signature = first["go_host"]["signature"]
    return {
        "target": {"symbol": name, "asm_file": target_asm_file(first["file"]), "march": march,
                   "go_sig": f"func {name}{signature[4:]}" if signature.startswith("func(") else signature},
        "sources": [row["function_id"] for row in rows], "c_file": (Path(CSRC) / package / f"{slugify(name, 'entry')}.c").as_posix(),
        "c_func": f"kp_{slugify(name, 'entry')}", "regions": regions,
    }


def blank_fields(value: Any, path: str = "") -> List[str]:
    """列出还没填的字段路径：空字符串和空列表都算没填。"""
    if value in ("", []):
        return [path]
    if isinstance(value, dict):
        return [name for key, item in value.items() for name in blank_fields(item, f"{path}.{key}" if path else key)]
    if isinstance(value, list):
        return [name for index, item in enumerate(value) for name in blank_fields(item, f"{path}[{index}]")]
    return []


def entry_blanks(entry: Dict[str, Any]) -> List[str]:
    return blank_fields({key: entry[key] for key in ("regions", "confirm", "differential") if entry.get(key)})


def option_arguments(options: Dict[str, Any]) -> List[str]:
    """计划里 `differential` 的每一项就是 `go_oracle.py verify` 的同名选项。"""
    arguments = []
    for name, value in options.items():
        for item in value if isinstance(value, list) else [value]:
            arguments += [f"--{name}", *(str(part) for part in (item if isinstance(item, list) else [item]))]
    return arguments


def call_sites(row: Dict[str, Any]) -> List[str]:
    """摘要里的全部调用位置、实参和守卫，供核对调用方时直接对照。"""
    listed = []
    for call in row.get("callers") or []:
        guards = " && ".join(guard["condition"] if guard.get("branch", True) else f"!({guard['condition']})" for guard in call.get("guards") or [])
        listed.append(f"{call['file']}:{call['line']} {call['function']}: ({', '.join(call.get('arguments') or [])})" + (f" when {guards}" if guards else ""))
    return listed


# ---------------------------------------------------------------- 执行

class Delivery:
    """一个包的交付过程。`record` 保存跨次运行沿用的选项、试跑结论和已通过的差分。"""

    def __init__(self, work_dir: Path, package: str, args: argparse.Namespace):
        from go_verify_gate import detect_negative_tags, normalize_pkg_spec
        from state_manager import default_project_root, load_state

        self.work_dir, self.package = work_dir, package
        self.state = load_state(work_dir)
        self.preflight = work_dir / "reports" / "preflight.json"
        self.context = confirmed_asm_context(self.state, self.preflight)
        self.go = str(self.context.get("go_bin") or "")
        if not self.go:
            raise ValueError("missing confirmed go_bin; rerun preflight and confirm")
        self.gofmt = str(Path(self.go).with_name("gofmt"))
        # 约束换算在子脚本里按 PATH 找 gofmt。
        os.environ["PATH"] = os.pathsep.join([str(Path(self.go).parent), os.environ.get("PATH", "")])
        tools = (load_json_dict(self.preflight).get("host") or {}).get("tools") or {}
        self.clang = str(args.clang or (tools.get("clang") or {}).get("path") or "clang")
        self.project = Path(args.project_root or default_project_root(work_dir)).resolve()
        self.source = Path(self.state.get("source_root") or self.project).resolve()
        self.spec = normalize_pkg_spec(package)
        self.negative_tags = list(dict.fromkeys([*detect_negative_tags(self.preflight), BASELINE_TAG]))
        self.slug = slugify(package, "root")
        self.csrc = Path(CSRC) / package
        self.plan_path = work_dir / self.csrc / "plan.json"
        self.home = work_dir / "build" / "deliver" / self.slug
        self.home.mkdir(parents=True, exist_ok=True)
        self.record_path = self.home / "delivery.json"
        self.record = {} if args.refresh else load_json_dict(self.record_path)
        self.record["package"] = package
        options = self.record.setdefault("options", {})
        options["march"] = args.march or options.get("march") or DEFAULT_MARCH
        options["in_place"] = bool(args.in_place or options.get("in_place"))
        options["reference_tags"] = args.reference_tags or options.get("reference_tags") or []
        options["reference"] = {**options.get("reference", {}), **dict(item.split("=", 1) for item in args.reference)}
        self.options = options
        # 长度分派不影响提取与试跑，单独记录，改动它不会让已有结论失效。
        cutoffs = self.record.setdefault("cutoff", {})
        for item in getattr(args, "cutoff", None) or []:
            name, _, value = item.partition("=")
            parameter, _, length = value.rpartition(":")
            cutoffs[name] = {"parameter": parameter, "length": int(length) if length.isdigit() else None, "fixed": length.isdigit()}
        self.record.setdefault("long_input", {}).update(item.split("=", 1) for item in getattr(args, "long_input", None) or [])
        briefs = load_json_dict(self.plan_path).get("briefs")
        self.tag = Path(briefs).parent.relative_to("matching").as_posix() if briefs else self.slug
        self.started = time.monotonic()
        self.done: List[str] = []
        self.outputs: List[Dict[str, Any]] = []
        self.variants: Dict[str, Dict[str, Any]] = {}
        self.pending: List[Dict[str, Any]] = []
        self.unclaimed: List[Dict[str, Any]] = []
        self.unsupported: List[Dict[str, Any]] = []

    # ---- 公共

    def save(self) -> None:
        atomic_write_json(self.record_path, self.record)

    def script(self, step: str, name: str, *arguments: Any) -> Tuple[int, str]:
        """运行一个现有脚本，完整输出写入步骤日志，返回退出码与标准输出。"""
        command = [sys.executable, "-B", str(_SCRIPTS / name), *(str(item) for item in arguments)]
        done = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=self.work_dir)
        with (self.home / f"{step}.log").open("a", encoding="utf-8") as log:
            log.write(f"$ {' '.join(command)}\n{done.stdout}{done.stderr}\n[exit {done.returncode}]\n")
        return done.returncode, done.stdout if done.stdout.strip() else done.stderr

    def expect(self, step: str, name: str, *arguments: Any, doc: str = "", hint: str = "") -> str:
        """运行必须成功的脚本；失败时停下并给出输出末尾。"""
        code, output = self.script(step, name, *arguments)
        if code:
            raise Stop([action(f"fix-{step}", (hint + ": " if hint else "") + shorten(output), doc=doc, log=self.log(step))])
        return output

    def log(self, step: str) -> str:
        return (self.home / f"{step}.log").relative_to(self.work_dir).as_posix()

    def plan(self) -> Dict[str, Any]:
        return load_json_dict(self.plan_path)

    def go_env(self, goarch: str) -> Dict[str, str]:
        from go_verify_gate import build_go_env

        return build_go_env(self.work_dir, "linux", goarch, preflight=self.preflight)

    def active_files(self, goarch: str) -> List[Path]:
        """该架构默认构建选用的 Go、汇编与头文件。"""
        fields = "".join(f"{{{{range .{name}}}}}{{{{println .}}}}{{{{end}}}}" for name in ("GoFiles", "CgoFiles", "SFiles", "HFiles"))
        done = subprocess.run([self.go, "list", "-e", *self.tags(), "-f", fields, self.spec], cwd=self.project, env=self.go_env(goarch),
                              capture_output=True, text=True, timeout=300)
        if done.returncode:
            raise ValueError(f"go list {self.spec} failed for {goarch}: {done.stderr.strip()[-TAIL:]}")
        return [self.project / self.package / name for name in sorted(set(done.stdout.split()))]

    def tags(self, *extra: str) -> List[str]:
        """确认过的构建标签加上本次要叠加的负向标签。"""
        names = [*str(self.context.get("tags") or "").replace(",", " ").split(), *extra]
        return ["-tags", ",".join(names)] if names else []

    # ---- 提取与匹配

    def analyze(self, force: bool = False) -> None:
        """提取、匹配并写出上下文包；AMD64 侧源码、构建条件、资产和引擎都没变时沿用。

        只看 AMD64 构建用到的文件：接线改的是 ARM64 一侧，重新提取会让退出构建的 Go 回退失去参考资格。
        """
        files = {path.name: hash_file_sha256(path) for path in self.active_files("amd64")}
        key = digest_of([self.context, registry_digest(), evidence.engine_digest(), files])
        briefs = self.work_dir / "matching" / self.tag / "migration-briefs.json"
        graph = self.work_dir / "analysis" / self.tag / "cpg.json"
        if force or self.record.get("analysis") != key or not briefs.is_file() or not graph.is_file():
            context = self.context
            extractor = self.work_dir / "build" / "plan9-cfg" / "plan9-cfg"
            places = ("--project-root", self.project, "--work-dir", self.work_dir)
            self.expect("analyze", "plan9-analysis/plan9_analyzer.py", "prepare", *places, "--build-go", self.go)
            native = ((load_json_dict(self.preflight).get("project") or {}).get("plan9_asm") or {}).get("sonic_native_asm_files")
            self.expect(
                "analyze", "plan9-analysis/plan9_analyzer.py", "analyze", *places, "--project-go", self.go, "--package-dir", self.package,
                "--tag", self.tag, "--extractor", extractor, "--save-cpg", "--amd64-level", context.get("amd64_level") or 1,
                *(["--go-version", context["go_version"]] if context.get("go_version") else []),
                *(["--tags", context["tags"]] if context.get("tags") else []), *(["--cgo"] if context.get("cgo") else []),
                *(["--exclude-preflight", self.preflight] if native else []), doc="plan9-layout-inputs.md",
            )
            self.expect("analyze", "plan9_match.py", *places, "--analysis-dir", f"analysis/{self.tag}")
            self.expect("analyze", "plan9_context.py", *places, "--analysis-dir", f"analysis/{self.tag}", "--package", self.package)
            self.record["analysis"] = key
            self.save()
        document = load_json_dict(briefs)
        self.rows = [row for row in document.get("briefs") or [] if Path(row["file"]).parent.as_posix() == self.package]
        self.by_id = {row["function_id"]: row for row in self.rows}
        if not self.rows:
            raise ValueError(f"no assembly function found in package {self.package}; check --package and the build context")

    def source_name(self, entry: Dict[str, Any]) -> str:
        """入口替代的源函数名。汇编入口可以改名，试跑记录与 Go 参考始终按源函数名查找。"""
        row = self.by_id.get(next(iter(entry.get("sources") or []), ""))
        return entry_name(row) if row else entry["target"]["symbol"]

    # ---- 试跑

    def undecided(self, plan: Dict[str, Any]) -> List[Dict[str, Any]]:
        """还没有人写 C 的入口：不在计划里、由试跑认定，或草稿的 C 文件还不存在。"""
        written = {source for entry in plan.get("entries") or [] if not is_adopted(entry)
                   and (not entry.get("c_file") or (self.work_dir / entry["c_file"]).is_file()) for source in entry.get("sources") or []}
        return [row for row in deliverable(self.rows) if row["function_id"] not in written]

    def adopt(self) -> None:
        """对未认定的入口试跑库内核。分不出内核时换一组输入再试，源码目录跑不起参考时改用工作副本。"""
        known, plan = self.record.setdefault("adopt", {}), self.plan()
        planned = {self.source_name(entry) for entry in plan.get("entries") or [] if is_adopted(entry)}
        references = digest_of([hash_file_sha256(path) for path in sorted((self.source / self.package).glob("*.go"))])
        wanted = {}
        for row in self.undecided(plan):
            name = entry_name(row)
            key = digest_of([row["function_id"], hash_file_sha256(self.project / row["file"]), references, registry_digest(), self.trial_options(name)])
            if (known.get(name) or {}).get("key") != key or (known[name]["status"] == "adopted") != (name in planned):
                wanted[name] = key
        if not wanted:
            return
        if platform.machine() != "aarch64":
            raise ValueError("library kernels are tried on the ARM64 target; run this command there")
        names = list(wanted)
        for start in range(0, len(names), TRIAL_BATCH):
            self.pause(len(names) - start)
            batch = names[start:start + TRIAL_BATCH]
            print(f"[deliver] trying library kernels for {', '.join(batch)} ({start + len(batch)}/{len(names)})", file=sys.stderr, flush=True)
            known.update({name: {**line, "key": wanted[name]} for name, line in self.trial(batch).items()})
            self.save()

    def trial_options(self, name: str) -> Dict[str, Any]:
        """一个入口的试跑结论取决于的选项：对全包生效的档位、原地约定和参考标签，加上它自己的参考函数。

        别的入口换了参考不影响这个入口的结论，所以不进它的键；没写入口名的参考对所有入口生效。
        """
        chosen = self.options["reference"]
        return {"march": self.options["march"], "in_place": self.options["in_place"], "reference_tags": self.options["reference_tags"],
                "reference": chosen.get(name) or chosen.get("", "")}

    def trial(self, names: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        """试跑一批入口，返回每个入口的结论。"""
        attempts = [(self.source, 1, lambda line: True), (self.source, 2, lambda line: line["status"] == "inconclusive")]
        if self.project != self.source and not self.record.get("wired"):
            attempts.append((self.project, 1, lambda line: line["status"] == "no-reference" and "did not run" in line["reason"]))
        found = {name: {"status": "", "reason": ""} for name in names}
        for tree, seed, applies in attempts:
            left = [name for name, line in found.items() if line["status"] != "adopted" and applies(line)]
            if not left:
                continue
            output = self.expect(
                "adopt", "plan9_adopt.py", "run", "--work-dir", self.work_dir, "--briefs", f"matching/{self.tag}/migration-briefs.json",
                "--package", self.package, "--tree", tree, "--go", self.go, "--clang", self.clang, "--march", self.options["march"],
                "--seed", seed, "--plan", self.csrc / "plan.json", *(["--in-place"] if self.options["in_place"] else []),
                *(part for name in left for part in ("--entry", name)),
                *(part for name, function in self.options["reference"].items() for part in ("--reference", f"{name}={function}")),
                *(part for tag in self.options["reference_tags"] for part in ("--reference-tags", tag)), doc="plan9-adopt.md",
            )
            for line in json.loads(output)["entries"]:
                kept = {key: line[key] for key in ("status", "reason", "receipt", "selected", "closest", "note") if line.get(key)}
                found[line["entry"]] = {"status": "", "reason": "", **kept, "tree": str(tree)}
        return found

    def pause(self, left: int) -> None:
        """时间用得差不多时先返回，剩下的入口留给下一次调用。"""
        if time.monotonic() - self.started > SOFT_SECONDS:
            raise Stop([action("rerun", f"{left} entries are left in this step; finished ones are recorded")])

    # ---- 计划

    def draft(self) -> None:
        """补全计划草稿：构建条件由源端汇编推出，没有认领的源函数写成待填条目。"""
        plan = self.plan() or {"schema_version": 2, "package": self.package, "briefs": f"matching/{self.tag}/migration-briefs.json",
                               "cpg": f"analysis/{self.tag}/cpg.json", "entries": []}
        before = digest_of(plan)
        if not plan.get("build_tags"):
            files = dict.fromkeys(row["file"] for row in deliverable(self.rows))
            plan["build_tags"] = target_constraint(constraint_of((self.project / name).read_text(encoding="utf-8"), self.gofmt) for name in files)
        # 没动过的草稿按当前摘要重写，已写了 C 或理由的保留。
        plan["entries"] = [entry for entry in plan["entries"] if is_adopted(entry) or not entry.get("c_file")
                           or (self.work_dir / entry["c_file"]).is_file() or any(region.get("reason") for region in entry.get("regions") or [])]
        claimed = {source for entry in plan["entries"] for key in ("sources", "forward_sources", "address_sources") for source in entry.get(key) or []}
        claimed.update(plan.get("query_sources") or [])
        groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for row in deliverable(self.rows):
            if row["function_id"] not in claimed and (row.get("go_host") or {}).get("signature"):
                groups.setdefault((row.get("variant_family") or row["symbol"], row["go_host"]["signature"]), []).append(row)
        plan["entries"] += [draft_entry(rows, self.package, self.options["march"], load_registry(default_assets_dir())) for rows in groups.values()]
        if digest_of(plan) != before:
            self.plan_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(self.plan_path, plan)
        self.unclaimed = [row for row in deliverable(self.rows)
                          if row["function_id"] not in claimed and not (row.get("go_host") or {}).get("signature")]

    def ready(self) -> None:
        """一次列出生成之前缺的全部东西：C 源、计划字段、调用方核对项和 Go 侧的声明与分派。"""
        items = [action("declare-entry", f"{row['symbol']} in {row['file']} has no Go declaration to take a signature from; "
                        "claim it in the plan entry that replaces it", entry=entry_name(row), file=(self.csrc / "plan.json").as_posix(), doc="plan9-channels.md")
                 for row in self.unclaimed]
        renamed = {item["entry"] for item in self.unsupported}
        items += self.unsupported
        items += [item for entry in self.plan()["entries"] if entry["target"]["symbol"] not in renamed for item in self.missing(entry)]
        side = self.go_side()
        # 依赖的包没有交付时本包无法通过门禁，其余事项等依赖做完再给。
        items = [item for item in side if item["action"] == "deliver-first"] or items + side
        if items:
            raise Stop(grouped(items))

    def missing(self, entry: Dict[str, Any]) -> List[Dict[str, Any]]:
        """一个入口还缺什么：C 源、理由，或采用内核之前要核对的调用方与常数。"""
        name, blanks = entry["target"]["symbol"], entry_blanks(entry)
        rows = [self.by_id[source] for source in entry.get("sources") or [] if source in self.by_id]
        plan_file = (self.csrc / "plan.json").as_posix()
        if is_adopted(entry):
            line = self.record.get("adopt", {}).get(self.source_name(entry), {})
            hints = [text for key, text in CONFIRMATIONS.items() if any(key in blank for blank in blanks)]
            detail = f"Fill the listed plan fields. {'; '.join(hints)}. If one cannot be shown, replace the region with your own C."
            return [action("confirm-callers", detail, entry=name, plan=plan_file, fields=blanks,
                           read=self.lifted(rows) if entry.get("confirm") else [], callers=[text for row in rows for text in call_sites(row)],
                           trial=line.get("note"), receipt=line.get("receipt"), doc="plan9-adopt.md")] if blanks else []
        c_file = str(entry.get("c_file") or "")
        absent = bool(c_file) and not (self.work_dir / c_file).is_file()
        if not absent and not blanks:
            return []
        channel = rows[0].get("channel") if rows else None
        tried = self.record.get("adopt", {}).get(self.source_name(entry), {})
        reading = [(self.csrc / f"{entry_name(row)}.context.json").as_posix() for row in rows if row.get("channel") == "B"]
        reading += self.lifted([row for row in rows if row.get("channel") != "B"])
        if "sve" in entry["target"]["march"]:
            # SVE 的谓词写法与 AVX-512 掩码对应，冗余档位里有时一并给出。
            variants = merged_variants(self.rows)
            reading += self.lifted([item for row in rows for item in variants.get(row["function_id"], [])
                                    if "AVX512" in ((item.get("fingerprints") or {}).get("isa_tags") or [])])
        nearest = dict.fromkeys(f"{item['kernel']} passed {item['passed']}/{item['total']}" for item in tried.get("closest") or [])
        reason = (tried.get("reason") or "").partition("\n")[0][:400]
        trial = f"no library kernel was adopted ({tried['status']}: {reason})" if tried.get("status") else ""
        doc = "plan9-scalar.md" if channel == "C" else "plan9-channels.md"
        primitives = sorted({item["asset"] for region in entry.get("regions") or [] for item in region.get("overrides") or [] if not item.get("basis")})
        if absent:
            return [action("write-c", "write the C function, then fill `reason`, `reads` and `checks` of the entry's regions in the plan" + (
                "; bind each listed library primitive in a region of its own, or fill the `basis` for not using it" if primitives else ""), entry=name, file=c_file,
                           function=entry.get("c_func"), signature=entry["target"]["go_sig"], channel=channel, primitives=primitives, read=reading, trial=trial,
                           closest=list(nearest)[:2], plan=plan_file, doc=doc)]
        return [action("complete-plan", "fill the listed plan fields", entry=name, plan=plan_file, fields=blanks, read=reading, doc=doc)]

    def lifted(self, rows: Iterable[Dict[str, Any]]) -> List[str]:
        """源函数还原后的逐指令语义，用来核对常数、极值和没有 Go 参考的计算。"""
        return [f"analysis/{self.tag}/{row['static_analysis']['directory']}/lifted.txt" for row in rows if row.get("static_analysis")]

    # ---- Go 侧接线

    def wire(self) -> None:
        """让 ARM64 构建选用生成的汇编：给出函数体的文件在目标约束下退出，缺的声明写进 `<输出名>.go`。"""
        import c2plan9

        plan, wired = self.plan(), self.record.setdefault("wired", {})
        before = self.record.get("wired_for") or plan["build_tags"]
        stale = [name for name in wired if (self.project / name).is_file() and before in (self.project / name).read_text(encoding="utf-8")]
        if before != plan["build_tags"] and stale:
            raise Stop([action("wire-go", f"`build_tags` changed after wiring; replace `{before}` with `{plan['build_tags']}` in these files, "
                               "including the matching `// +build` lines", files=stale)])
        self.record["wired_for"] = plan["build_tags"]
        if self.record.get("cutoff"):
            self.dispatch_by_length(plan)
        found = self.go_bodies()
        active = self.active_files("arm64")
        targets = {entry["target"]["symbol"]: entry["target"] for entry in plan["entries"]}
        wrappers = {(entry.get("wrapper") or {}).get("function"): str((entry.get("wrapper") or {}).get("file") or "") for entry in plan["entries"]}
        # 计划声明的包装函数就在 ARM64 构建里，退出的只是其他文件里的同名旧实现。
        bodies = {self.project / row["file"] for row in found if row["name"] in {*targets, *wrappers} and row["file"] != wrappers.get(row["name"])} & set(active)
        for path in sorted(bodies):
            taken = sorted(row["name"] for row in found if self.project / row["file"] == path and row["name"] in targets)
            if set(conjuncts(plan["build_tags"])) <= set(conjuncts(constraint_of(path.read_text(encoding="utf-8"), self.gofmt))):
                raise Stop([action("wire-go", f"{path.relative_to(self.project).as_posix()} is built only together with the assembly and gives {', '.join(taken)} a Go body, "
                                   "so excluding it would remove the function. Rename `target.symbol` and `target.go_sig` in the plan and declare the Go function as the "
                                   "entry's `wrapper`; to send short inputs to Go, use --cutoff instead", entries=taken, plan=(self.csrc / "plan.json").as_posix(),
                                   doc="plan9-deliver.md")])
            path.write_text(exclude_target(path.read_text(encoding="utf-8"), plan["build_tags"], self.gofmt), encoding="utf-8")
            wired[path.relative_to(self.project).as_posix()] = "excluded"
        text = "\n".join(path.read_text(encoding="utf-8") for path in active if path not in bodies and path.suffix == ".go")
        missing: Dict[Path, List[str]] = {}
        for name, target in targets.items():
            if f"func {name}(" not in text:
                missing.setdefault((self.project / target["asm_file"]).with_suffix(".go"), []).append(target["go_sig"])
        name = next((row["go_host"]["package"] for row in self.rows if row.get("go_host")), "")

        def declarations(signatures: List[str]) -> str:
            return c2plan9._format_go_decls_file("ARM64 side of this package: add the constants and dispatch functions this architecture needs here.",
                                                 plan["build_tags"], name, signatures)

        for path, signatures in sorted(missing.items()):
            relative = path.relative_to(self.project).as_posix()
            for signature in list(signatures):
                try:
                    declarations([signature])
                except (ValueError, RuntimeError) as exc:
                    signatures.remove(signature)
                    self.unsupported.append(action(
                        "change-signature", "give `target.go_sig` a signature the generator accepts, name the Go function that keeps the source signature in "
                        "the entry's `wrapper` (`{\"file\": ..., \"function\": ...}`), and define that function in the ARM64 file",
                        entry=next(symbol for symbol, target in targets.items() if target["go_sig"] == signature), signature=signature, reason=str(exc),
                        file=relative, plan=(self.csrc / "plan.json").as_posix(), doc="plan9-plan-records.md"))
            if not signatures:
                continue
            if path.is_file():
                current = path.read_text(encoding="utf-8")
                absent = [text for text in signatures if text.split("(")[0] + "(" not in current]
                if not absent:
                    raise Stop([action("wire-go", f"{relative} declares {', '.join(signatures)} but is not part of the ARM64 build; "
                                       f"its constraint should be `{plan['build_tags']}`", file=relative)])
                path.write_text(current.rstrip("\n") + "\n\n" + "\n\n".join(f"//go:noescape\n{text}" for text in absent) + "\n", encoding="utf-8")
            else:
                path.write_text(declarations(signatures), encoding="utf-8")
            wired[relative] = "declared"
        self.save()

    def go_bodies(self) -> List[Dict[str, Any]]:
        """提取时 ARM64 构建里带函数体的 Go 定义。"""
        graph = load_json_dict(self.work_dir / "analysis" / self.tag / "cpg.json")
        return [row for item in graph.get("go_host_packages") or [] if item["goarch"] == "arm64" and Path(item["directory"]).as_posix() == self.package
                for row in item.get("target_definitions") or [] if row["main"] and row["kind"] == "body"]

    def short_side(self, name: str) -> Tuple[str, List[str]]:
        """处理短输入的 Go 实现：原来的可移植实现改名为 `<入口>Short`，连同它用到的导入行；包里没有时返回空串。"""
        defined = {self.project / row["file"] for row in self.go_bodies() if row["name"] == name}
        mark = f"!({self.plan()['build_tags']})"
        for path in sorted((self.project / self.package).glob("*.go")):
            source = path.read_text(encoding="utf-8")
            # 旧实现接线后不在 ARM64 构建里，约束里的排除条件就是接线时写下的。
            if path not in defined and mark not in source.partition("\npackage ")[0]:
                continue
            if text := go_function_text(source, name):
                return re.sub(rf"^func\s+{re.escape(name)}\b", f"func {local_name(name)}Short", text), imports_used(source, text)
        return "", []

    def dispatch_by_length(self, plan: Dict[str, Any]) -> None:
        """按 `--cutoff` 让短输入走 Go：汇编入口改名，原函数名留给 Go 侧的长度判断。内核的 C 源与试跑回执都不变。"""
        entries = {self.source_name(entry): entry for entry in plan["entries"]}
        changed = False
        for name, option in self.record["cutoff"].items():
            entry = entries.get(name)
            if entry is None:
                raise ValueError(f"--cutoff names {name}, which is not an entry of this package; entries: {', '.join(sorted(entries))}")
            path = (self.project / entry["target"]["asm_file"]).with_suffix(".go")
            text = path.read_text(encoding="utf-8") if path.is_file() else ""
            base = local_name(name)
            assembly, short = f"{base}Asm", f"{base}Short"
            before = entry["target"]["go_sig"]
            written = re.search(rf"^const {re.escape(base)}Cutoff = \d+$", text, re.M)
            if entry.get("wrapper") and not written:
                raise ValueError(f"{name} already has a wrapper of its own; put the length check there")
            if not entry.get("wrapper"):
                # 重新试跑会写回原来的入口名，所以每次都按计划现状改名。
                entry["target"].update(symbol=assembly, go_sig=before.replace(f"func {name}(", f"func {assembly}(", 1))
                entry["wrapper"] = {"file": path.relative_to(self.project).as_posix(), "function": name}
                changed = True
                # 旧名的生成产物会与同名的分派函数冲突，删掉后由本次重新生成。
                old = path.with_suffix(".s")
                if old.is_file() and inspect_asm_header(old.read_text(encoding="utf-8", errors="ignore"))["c2plan9_generated"]:
                    old.unlink()
            if written:
                if option["fixed"]:
                    self.set_cutoff(path, base, option["length"])
                continue
            condition, arguments, returns = length_expression(before, option["parameter"])
            package = "\n".join(item.read_text(encoding="utf-8") for item in sorted((self.project / self.package).glob("*.go")))
            clash = [item for item in (assembly, short, f"{base}Cutoff") if re.search(rf"\b{item}\b", package)]
            if clash:
                raise ValueError(f"the package already uses {', '.join(clash)}; add the length check by hand through the entry's `wrapper`")
            fallback, imports = self.short_side(name)
            if not fallback:
                raise Stop([action("write-short", f"no Go body of {name} was found to handle short inputs; write `{short}` with the same signature in the ARM64 file, "
                                   "then declare the length check through the entry's `wrapper`", entry=name, file=path.relative_to(self.project).as_posix(),
                                   doc="plan9-deliver.md")])
            call, give = f"({', '.join(arguments)})", "return " if returns else ""
            dispatch = (
                f"// {base}Cutoff is the length from which the assembly is faster than Go on the target machine.\n"
                f"const {base}Cutoff = {option['length'] or DEFAULT_CUTOFF}\n\n"
                f"{before} {{\n\tif {condition} < {base}Cutoff {{\n\t\t{give}{short}{call}\n{'' if returns else chr(9) * 2 + 'return' + chr(10)}\t}}\n"
                f"\t{give}{assembly}{call}\n}}\n\n// {short} is the portable implementation of {name}, used for short inputs.\n"
                f"{fallback}\n\n//go:noescape\n{before.replace(f'func {name}(', f'func {assembly}(', 1)}\n")
            # 原来的无体声明由上面的函数取代。
            text = re.sub(rf"(?:^//[^\n]*\n)*^func {re.escape(name)}\([^{{\n]*\n+", "", text, count=1, flags=re.M)
            if not text:
                import c2plan9

                owner = next(row["go_host"]["package"] for row in self.rows if row.get("go_host"))
                text = c2plan9._format_go_decls_file("ARM64 side of this package: add the constants and dispatch functions this architecture needs here.",
                                                     plan["build_tags"], owner, [before]).replace(f"//go:noescape\n{before}\n", "")
            missing = [line for line in imports if line.removeprefix("import ") not in text]
            if missing:
                text = re.sub(r"^(package \w+[^\n]*\n)", lambda match: match[1] + "\n" + "\n".join(missing) + "\n", text, count=1, flags=re.M)
            done = subprocess.run([self.gofmt], input=text.rstrip("\n") + "\n\n" + dispatch, capture_output=True, text=True, timeout=30)
            if done.returncode:
                raise ValueError(f"cannot write the length check of {name}: {done.stderr.strip()[-TAIL:]}")
            path.write_text(done.stdout, encoding="utf-8")
        if changed:
            atomic_write_json(self.plan_path, plan)

    @staticmethod
    def set_cutoff(path: Path, base: str, length: int) -> None:
        text = path.read_text(encoding="utf-8")
        updated = re.sub(rf"^(const {re.escape(base)}Cutoff = )\d+$", rf"\g<1>{length}", text, flags=re.M)
        if updated != text:
            path.write_text(updated, encoding="utf-8")

    def go_side(self) -> List[Dict[str, Any]]:
        """Go 侧还缺的声明与调用：ARM64 编译错误里除去等待汇编的那些，以及没有任何调用方的入口。"""
        items, active = self.compile("arm64"), [path for path in self.active_files("arm64") if path.suffix == ".go"]
        text = "\n".join(path.read_text(encoding="utf-8") for path in active)
        idle: Dict[str, List[Dict[str, Any]]] = {}
        for entry in self.plan()["entries"]:
            name = entry["target"]["symbol"]
            uses = len(re.findall(rf"\b{re.escape(name)}\b", text)) - text.count(f"func {name}(") - text.count(f"// {name}")
            if uses <= 0 and not name[0].isupper():
                idle[name] = [self.by_id[source] for source in entry.get("sources") or [] if source in self.by_id]
        if idle:
            rows = [row for group in idle.values() for row in group][:3 * BATCH]
            owners = dict.fromkeys(str(call.get("function") or "").rsplit(".", 1)[-1] for row in rows for call in row.get("callers") or [])
            items.append(action("wire-go", "nothing in the ARM64 build calls these entries; define the calling functions in the ARM64 file so that they do, "
                                "and add `&& !(<target_constraint>)` to the file that defines them for ARM64 today", entries=list(idle),
                                target_constraint=self.plan()["build_tags"],
                                callers=[text for row in rows for text in call_sites(row)], declared_at=self.declarations(owners)))
        return items

    def compile(self, goarch: str, *tags: str) -> List[Dict[str, Any]]:
        """编译一次本包，把错误整理成待办；汇编还没生成时缺函数体不算错误。"""
        from go_verify_gate import run_step

        step = run_step("build", [self.go, "build", "-gcflags=-e", "-o", os.devnull, *self.tags(*tags), self.spec], self.project, self.go_env(goarch),
                        600, keep_full_output=True)
        lines = [line for line in step.pop("full_output").splitlines() if line.strip()]
        plan = self.plan()
        files = sorted({Path(entry["target"]["asm_file"]).with_suffix(".go").as_posix() for entry in plan["entries"]})
        if goarch == "arm64" and not tags and any(not (self.project / name).with_suffix(".s").is_file() for name in files):
            lines = [line for line in lines if MISSING_BODY not in line]
        errors = [line for line in lines if not line.startswith("# ")]
        if step["passed"] or not errors:
            return []
        name = " ".join([goarch, *tags])
        if step.get("error_kind"):
            return [action("fix-environment", f"{step['error_kind']}: {' '.join(errors)[-TAIL:]}")]
        failed = [line.split()[1] for line in lines if line.startswith("# ")]
        waiting = sorted({package for package in self.waiting() if package != self.package for item in failed if item.endswith("/" + package)})
        if waiting:
            return [action("deliver-first", f"the {name} build needs packages whose assembly is not migrated yet; run them with --package first", packages=waiting)]
        excluded = [path for path, kind in self.record.get("wired", {}).items() if kind == "excluded"]
        return [action("wire-go", f"the {name} build fails; declare what is missing in the ARM64 file of this package", files=files,
                       errors=errors[:12],
                       more=max(0, len(errors) - 12) or None, left_the_arm64_build=excluded,
                       declared_at=self.declarations(dict.fromkeys(_UNDEFINED.findall("\n".join(errors)))))]

    def declarations(self, names: Iterable[str]) -> List[str]:
        """这些名字在包内的声明行，补写 ARM64 一侧时直接对照。"""
        wanted, found = "|".join(re.escape(name) for name in names if name), []
        if not wanted:
            return found
        single, member = re.compile(rf"(?:func|var|const|type)\s+(?:{wanted})\b"), re.compile(rf"\s+(?:{wanted})\b")
        for path in sorted((self.project / self.package).glob("*.go")):
            block = False
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                block = line.rstrip().endswith("(") if re.match(r"(?:var|const|type)\s*\(", line) else block and not line.startswith(")")
                if not path.name.endswith("_test.go") and (single.match(line) or block and member.match(line)):
                    found.append(f"{path.relative_to(self.project).as_posix()}:{number}: {line.strip()}")
        return found[:20]

    def waiting(self) -> List[str]:
        return waiting_packages(self.work_dir)

    # ---- 生成

    def generate(self) -> None:
        """物化计划并生成汇编。已有的非生成产物不覆盖。"""
        for name in sorted({entry["target"]["asm_file"] for entry in self.plan()["entries"]}):
            path = self.project / name
            if path.is_file() and not inspect_asm_header(path.read_text(encoding="utf-8", errors="ignore"))["c2plan9_generated"]:
                raise Stop([action("choose-output", f"{name} exists and was not generated here; set another target.asm_file in the plan", file=name)])
        arguments = ("materialize", "--work-dir", self.work_dir, "--plan", self.csrc / "plan.json", "--project-root", self.project, "--clang", self.clang)
        code, output = self.script("generate", "plan9_plan.py", *arguments)
        if code == 2:  # 证据过期等输入问题：重新提取一次再试。
            self.analyze(force=True)
            code, output = self.script("generate", "plan9_plan.py", *arguments)
        try:
            result = json.loads(output)
        except ValueError:
            result = {}
        if code or not result.get("outputs"):
            validation = result.get("validation") or {}
            problems = result.get("problems") or [*(validation.get("failures") or []), *(validation.get("pending") or [])]
            raise Stop([action("fix-plan", "the plan was rejected; correct it or the C source it names", file=(self.csrc / "plan.json").as_posix(),
                               problems=problems[:8] or output.strip()[-TAIL:], more=max(0, len(problems) - 8) or None,
                               log=self.log("generate"), doc="plan9-failure-handling.md")])
        self.outputs = result["outputs"]
        for item in self.outputs:
            built = json.loads(self.expect("generate", "c2plan9.py", "--batch", item["manifest"], "--go", self.go, "--clang", self.clang,
                                           "--build-record", self.build_record(item), doc="plan9-failure-handling.md",
                                           hint=f"the C source of {item['asm_file']} was not accepted"))
            self.variants.update({variant["go_name"]: variant for variant in built.get("variants") or []})

    def build_record(self, output: Dict[str, Any]) -> Path:
        return self.work_dir / "reports" / "plan9" / self.package / f"{Path(output['asm_file']).stem}.build.json"

    def delivered(self) -> Dict[str, Tuple[Dict[str, Any], List[Dict[str, Any]]]]:
        """本次生成的全部入口（含转发入口）及其输出文件和来源。"""
        return {name: (output, sources) for output in self.outputs for name, sources in output["entry_sources"].items()}

    # ---- 构建检查

    def build(self) -> None:
        """差分前确认各种构建都通过：编译失败会占用差分的失败次数，所以在这里先解决。"""
        for goarch, tags in [("arm64", ()), *(("arm64", (tag,)) for tag in self.negative_tags), ("amd64", ())]:
            items = self.compile(goarch, *tags)
            if items:
                raise Stop(items)

    # ---- 长度阈值

    def long_input(self, entry: Dict[str, Any]) -> str:
        """入口只看长输入时返回依据，否则返回空串。认定的内核看算子声明，自写的看 `--long-input`。"""
        declared = self.record.get("long_input", {}).get(self.source_name(entry), "")
        asset = str(entry["regions"][0].get("asset") or "") if is_adopted(entry) else ""
        return declared or (f"operator {asset} processes bulk data" if long_input_only(load_registry(default_assets_dir())["operators"].get(asset)) else "")

    def calibrate(self) -> None:
        """在目标机实测短输入：汇编在短输入上更慢时，从实测的长度起才用汇编，短输入交给原来的 Go 实现。

        只看长输入的入口、自带包装函数的入口和没有 Go 实现的入口不测。内核没变时沿用上次的结论。
        """
        cutoffs, measured, added = self.record.setdefault("cutoff", {}), self.record.setdefault("short_input", {}), False
        for entry in self.plan()["entries"]:
            name, target = self.source_name(entry), entry["target"]
            option, base = cutoffs.get(name), local_name(name)
            # 输出允许不同的实现可能共用内部状态，不能按长度混用。
            if option["fixed"] if option else entry.get("wrapper") or self.long_input(entry) or "round-trip" in (entry.get("differential") or {}):
                continue
            source = self.work_dir / str(entry.get("c_file") or "")
            key = digest_of([entry["regions"], target["march"], hash_file_sha256(source) if source.is_file() else "", (option or {}).get("parameter") or ""])
            if (option or measured.get(name) or {}).get("key") == key:
                continue
            extra: List[Any] = []
            if not option:
                fallback, imports = self.short_side(name)
                if not fallback or not re.search(r"\[\]|\bstring\b", target["go_sig"].partition(")")[0]):
                    continue
                owner = next(row["go_host"]["package"] for row in self.rows if row.get("go_host"))
                beside = self.home / f"{slugify(name, 'entry')}_short_test.go"
                beside.write_text("\n".join([f"package {owner}", "", *imports, "", fallback, ""]), encoding="utf-8")
                extra = ["--test-file", beside]
            row = self.by_id[entry["sources"][0]]
            print(f"[deliver] timing short inputs of {name}", file=sys.stderr, flush=True)
            code, output = self.script(
                "calibrate", "go_oracle.py", "cutoff", "--work-dir", self.work_dir, "--tree", self.project, "--go", self.go, "--preflight", self.preflight,
                "--package", self.package, "--entry", target["symbol"], "--signature", target["go_sig"], "--reference", f"{base}Short", *extra,
                *(part for kind, layout in (row["go_host"].get("numeric_types") or {}).items() for part in ("--numeric-type", f"{kind}={layout}")))
            if code and option:
                raise Stop([action("fix-calibrate", shorten(output), entry=name, log=self.log("calibrate"), doc="plan9-short-input.md")])
            if code:
                # 测不了不影响交付：性能对比仍会检查短输入，届时可用 --cutoff 给出长度。
                measured[name] = {"key": key, "skipped": shorten(output)[-400:]}
                continue
            result = json.loads(output)
            if option and result["length"] is None:
                raise Stop([action("tune-long-input", "the assembly is not faster than Go at the longest measured length, so a length check cannot help; "
                                   "improve the C source first", entry=name, points=result["points"][-4:], doc="plan9-short-input.md")])
            measured[name] = {"key": key, "length": result["length"], "points": result["points"]}
            if option:
                option.update(key=key, length=result["length"])
                self.set_cutoff((self.project / target["asm_file"]).with_suffix(".go"), base, result["length"])
            elif result["length"]:
                cutoffs[name], added = {"parameter": "", "length": result["length"], "fixed": False, "key": key}, True
        self.save()
        if added:
            for step in ("wire", "ready", "generate", "build"):
                getattr(self, step)()

    # ---- 差分

    def oracle_arguments(self, entry: Dict[str, Any]) -> List[str]:
        """差分参数：认定的入口取自试跑回执，自写入口取自上下文包，计划里的 `differential` 与调用方证据最后追加。"""
        target, rows = entry["target"], [self.by_id[source] for source in entry["sources"]]
        # 有包装时差分测 Go 侧的包装函数：它的签名与源函数一致，长度阈值两侧和参数转换都在覆盖范围内。
        wrapper = entry.get("wrapper") or {}
        name = wrapper.get("function") or target["symbol"]
        signature = target["go_sig"]
        if wrapper:
            signature = f"func {name}{rows[0]['go_host']['signature'][4:]}"
        files = [target["asm_file"], *([wrapper["file"]] if wrapper else [])]
        restored = (entry.get("differential") or {}).get("round-trip")
        if restored:
            # 输出允许不同时由包内测试还原输入，不与另一个实现对拍，其余对拍选项都用不上。
            return ["--entry", target["symbol"], "--package", self.package, "--signature", target["go_sig"], *(text for file in files for text in ("--asm-file", file)),
                    *(text for row in rows for text in ("--function-id", row["function_id"])), *option_arguments({"round-trip": restored})]
        arguments = ["--entry", name, *(text for file in files for text in ("--asm-file", file)), *(text for row in rows for text in ("--function-id", row["function_id"]))]
        if is_adopted(entry):
            region = entry["regions"][0]
            receipt, line = load_json_dict(self.work_dir / region["receipt"]), self.record["adopt"][self.source_name(entry)]
            if Path(line["tree"]) == self.project:
                receipt["reference"]["tags"] = [BASELINE_TAG]
            arguments += reference_arguments(rows[0], receipt, Path(line["tree"]))
            arguments += [text for rule in receipt["requires"] for text in (ALIAS_RULES[rule][1], region["caller_evidence"])]
        else:
            row = rows[0]
            context = self.work_dir / self.csrc / f"{entry_name(row)}.context.json"
            arguments += ["--package", self.package, "--signature", signature, "--baseline-tree", str(self.source)]
            arguments += [text for name, layout in (row["go_host"].get("numeric_types") or {}).items() for text in ("--numeric-type", f"{name}={layout}")]
            arguments += (["--context", str(context)] if row.get("channel") == "B" and context.is_file() else
                          ["--function-json", str(self.work_dir / "analysis" / self.tag / row["static_analysis"]["directory"] / "function.json")])
        return arguments + option_arguments(entry.get("differential") or {})

    def differential(self) -> None:
        """逐入口做正式差分；汇编和参数没变且上次通过的沿用。"""
        known, items, stopped = self.record.setdefault("differential", {}), [], False
        entries = self.plan()["entries"]
        for position, entry in enumerate(entries):
            name, asm = entry["target"]["symbol"], self.project / entry["target"]["asm_file"]
            arguments = self.oracle_arguments(entry)
            beside = [self.project / entry["wrapper"]["file"]] if entry.get("wrapper") else []
            if "--round-trip" in arguments:
                beside += sorted((self.project / self.package).glob("*.go"))
            key = digest_of([arguments, hash_file_sha256(asm), *(hash_file_sha256(path) for path in beside)])
            if (known.get(name) or {}).get("key") == key and known[name]["status"] in ("passed", "needs-signoff"):
                continue
            if not items:
                self.pause(len(entries) - position)
            print(f"[deliver] differential of {name} ({position + 1}/{len(entries)})", file=sys.stderr, flush=True)
            _, output = self.script("differential", "go_oracle.py", "verify", "--work-dir", self.work_dir, "--tree", self.project,
                                    "--go", self.go, "--preflight", self.preflight, *arguments)
            try:
                result = json.loads(output)
            except ValueError:
                result = {"status": "error", "message": output.strip()[-TAIL:]}
            known[name] = {"key": key, "status": result["status"], "mode": result.get("oracle_mode"), "receipt": result.get("receipt_path"),
                           "verification": result.get("verification_status")}
            self.save()
            if result["status"] in ("passed", "needs-signoff"):
                continue
            plan_file = (self.csrc / "plan.json").as_posix()
            if result["status"] == "environment":
                # 模块下载、鉴权或差分驱动自己的问题：候选没有被测到，也没有占用尝试次数，不是要改 C 的失败。
                items.append(action("fix-environment", f"{result.get('error_kind') or 'environment'}: {result.get('next_action') or ''}", entry=name,
                                    plan=plan_file, reason=str((result.get("verdict") or {}).get("reason") or "")[-TAIL:],
                                    receipt=result.get("receipt_path"), doc="plan9-diff-oracle.md", log=self.log("differential")))
                continue
            if result["status"] == "error":
                # 差分没有跑起来：缺的选项填在计划里，不是按反例改 C。
                items.append(action("fix-plan", DIFFERENTIAL_OPTIONS, entry=name, plan=plan_file, problems=[str(result.get("message") or "")[-TAIL:]],
                                    doc="plan9-diff-oracle.md", log=self.log("differential")))
                continue
            stopped = stopped or result["status"] == "stopped"
            example = result.get("counterexample") or {}
            detail = str(result.get("message") or f"{result['status']}: {result.get('next_action') or ''}")
            if example:
                detail += (" If no caller can pass this input, say so in the plan entry instead: "
                           '`"differential": {"guaranteed": [["<condition such as len(p) >= 32>", "<file:line>"]]}`. '
                           "If the package allows different output, as compressors do, prove that it can be restored: "
                           '`"differential": {"round-trip": [["<test>", "<standard library decoder>", "<reason, file:line>"]]}`.')
            if is_adopted(entry):
                detail += " Otherwise replace the adopted region with your own C."
            rows = [self.by_id[source] for source in entry.get("sources") or [] if source in self.by_id]
            items.append(action("fix-difference", detail, entry=name, file=entry.get("c_file"), plan=plan_file,
                                counterexample={key: example[key] for key in ("failure_class", "case", "case_kind", "length", "first_diff_offset", "attempt")
                                                if example.get(key) is not None}, callers=[text for row in rows for text in call_sites(row)],
                                reason=str((result.get("verdict") or {}).get("reason") or "")[-TAIL:], receipt=result.get("receipt_path"),
                                doc="plan9-diff-oracle.md", log=self.log("differential")))
        if items:
            raise Stop(grouped(items), "stopped" if stopped else "action-needed")

    # ---- 门禁、登记与检查点

    def gate(self) -> None:
        """单包门禁：构建、短测试、双标签与 `.abi0` 符号。"""
        self.receipt = self.work_dir / "build" / "verify" / f"{self.slug}_pkg.json"
        code, output = self.script(
            "gate", "go_verify_gate.py", "pkg", "--project-root", self.project, "--work-dir", self.work_dir, "--pkg", self.package, "--stage", "quick",
            "--preflight", self.preflight, "--go", self.go, "--out", self.receipt,
            *(part for item in self.outputs for part in ("--asm-file", item["asm_file"], "--build-record", self.build_record(item))),
            *(part for name in self.delivered() for part in ("--expect-symbol", name)))
        if code:
            failed = next((step for step in load_json_dict(self.receipt).get("steps") or [] if not step.get("passed")), {})
            raise Stop([action("fix-gate", f"{failed.get('name', 'gate')}: {str(failed.get('output_tail') or output).strip()[-TAIL:]}",
                               log=self.log("gate"), doc="plan9-failure-handling.md")])

    def tier(self, name: str, entry: Dict[str, Any]) -> str:
        """登记的档位：认定内核用其档位，自写 C 看生成结果里实际出现的向量指令。"""
        if is_adopted(entry):
            return entry["regions"][0]["tier"]
        variant = self.variants.get(name) or {}
        vector = (variant.get("hot_loop_vec_mem") or 0) + (variant.get("hot_loop_vec_arith") or 0)
        return "sve" if variant.get("hot_loop_sve_ops") else "neon" if vector else "scalar"

    def register(self) -> None:
        """按源符号登记每个入口；同文件的 CPU 探测函数登记为源端处置。"""
        from state_manager import load_state

        entries = {entry["target"]["symbol"]: entry for entry in self.plan()["entries"]}
        owners = {source: entry for entry in entries.values() for key in ("sources", "forward_sources", "address_sources") for source in entry.get(key) or []}
        common = ("entry", "--work-dir", self.work_dir, "--project-root", self.project, "--pkg", self.package, "--status", "done")
        candidates = []
        registered = {symbol for target in load_state(self.work_dir)["required_targets"] if (target.get("package") or ".") == self.package
                      for symbol in target.get("symbol_map") or {}}
        for name, (output, sources) in self.delivered().items():
            entry = entries.get(name) or owners[sources[0]["function_id"]]
            proof = self.record["differential"][entry["target"]["symbol"]]
            tier = self.tier(entry["target"]["symbol"], entry)
            asset = entry["regions"][0].get("asset") if len(entry["regions"]) == 1 else None
            scalar = [] if name not in (output.get("channel_c_entries") or {}) else [
                "--oracle-mode", proof["mode"], "--verification-status", proof["verification"], "--oracle-receipt", proof["receipt"]]
            self.expect(
                "register", "state_manager.py", *common, "--symbol", name, "--route", "c2plan9", "--c2plan9-generated", "--operator-id", asset or "none",
                "--selected-isa", tier, "--asm-file", output["asm_file"], "--abi0-verified", "--dual-tags-ok",
                *(part for source in [*sources, *(output.get("merged_sources") or {}).get(name, [])] for part in ("--source-symbol", source["symbol"])), "--build-record", self.build_record(output),
                "--gate-receipt", self.receipt, "--fix-note",
                f"{'adopted ' + asset if is_adopted(entry) else 'own C'}; {proof['mode']} differential {proof['status']}"
                + ("; output bytes and compression ratio not compared" if proof["mode"] == "round-trip" else ""),
                *(["--replaces", old] if (old := (entry.get("wrapper") or {}).get("function")) in registered - {name} else []),
                *(["--cutoff-applied"] if self.source_name(entry) in self.record.get("cutoff", {}) else []),
                *scalar, doc="plan9-plan-records.md")
            candidates.append(f"{self.package}:{name}:{slugify(name, 'entry')}-{tier}:{tier}:{output['asm_file']}")
            if proof["status"] == "needs-signoff":
                self.pending.append(action("sign-off", "no runtime oracle ran for this entry; the release gate waits for a human sign-off", entry=name,
                                           receipt=proof["receipt"], doc="plan9-scalar.md"))
        self.record["candidates"] = candidates
        self.record["long_inputs"] = [f"{self.package}:{name}={basis}" for name, entry in entries.items() if (basis := self.long_input(entry))]

        def targets() -> List[Dict[str, Any]]:
            return [target for target in load_state(self.work_dir)["required_targets"] if (target.get("package") or ".") == self.package]

        listed = {str(symbol).lstrip("·") for target in targets() if target.get("kernel_kind") != "hw-probe" for symbol in target.get("symbols") or []}
        items = []
        for name in [entry_name(row) for row in self.rows if row.get("scope_status") == "hw-probe" and entry_name(row) in listed]:
            code, output = self.script("register", "state_manager.py", *common, "--symbol", name, "--source-symbol", name, "--route", "na",
                                       "--note", "CPU feature probe; not needed on ARM64")
            if code:
                items.append(action("review-probe", "the entries of this package are registered; this CPU probe could not be proved unnecessary on ARM64, and "
                                    f"the release gate keeps waiting for it. Do not rewrite the AMD64 source to avoid the check. {output.strip()[-TAIL:]}",
                                    entry=name, log=self.log("register"), doc="plan9-source-disposition.md"))
        left = {target["id"]: target.get("remaining_symbols") or target["status"] for target in targets() if target.get("status") in ("pending", "in_progress")}
        if left and not items:
            items.append(action("cover-symbols", "these source symbols have no registered delivery or disposition; claim them as `sources` of the entry "
                                "that replaces them, or register why they need none", remaining=left, doc="plan9-source-disposition.md"))
        if items:
            raise Stop([*self.pending, *items])

    def checkpoint(self) -> None:
        """在工作副本提交本包改动，作为回退点。"""
        from migration_workspace import git

        if not (self.project / ".git").exists() or not git(self.project, "status", "--porcelain", "--", self.package).strip():
            return
        git(self.project, "add", "--all", "--", self.package)
        git(self.project, "-c", "user.name=Migration", "-c", "user.email=migration@local", "commit", "--quiet", "-m",
            f"{self.package}: ARM64 assembly for {', '.join(sorted(self.delivered()))}")

    # ---- 汇总

    def run(self) -> Dict[str, Any]:
        """依次执行各步骤，停下或完成时返回同一种结果。"""
        result: Dict[str, Any] = {"status": "delivered", "package": self.package}
        for log in self.home.glob("*.log"):
            log.unlink()
        for step in STEPS:
            started = time.monotonic()
            print(f"[deliver] {self.package}: {step}", file=sys.stderr, flush=True)
            try:
                getattr(self, step)()
            except Stop as stop:
                result.update(status=stop.status, stopped_at=step)
                self.pending = stop.items
                break
            except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
                result.update(status="error", stopped_at=step, message=f"{type(exc).__name__}: {exc}")
                break
            self.done.append(step)
            self.record.setdefault("seconds", {})[step] = round(time.monotonic() - started, 1)
        self.record.update(status=result["status"], updated_at=now_iso())
        self.save()
        result.update(done=self.done, entries=self.summary())
        if self.pending:
            result["next"] = self.pending
        return result

    def summary(self) -> List[Dict[str, Any]]:
        listed = []
        for entry in self.plan().get("entries") or []:
            name = entry["target"]["symbol"]
            region = entry["regions"][0] if is_adopted(entry) else {}
            warnings = [item.get("code") or item.get("message") for item in (self.variants.get(name) or {}).get("health_warnings") or []]
            cutoff = self.record.get("cutoff", {}).get(self.source_name(entry)) or {}
            skipped = (self.record.get("short_input", {}).get(self.source_name(entry)) or {}).get("skipped")
            listed.append({"entry": name, **({"assembly_from_length": cutoff["length"]} if cutoff else {}), **({"short_input_not_timed": skipped} if skipped else {}),
                           "implementation": f"adopted {region['asset']}/{region['tier']}" if region else "own C",
                           "differential": (self.record.get("differential", {}).get(name) or {}).get("status", "pending"),
                           **({"warnings": warnings} if warnings else {})})
        return listed


# ---------------------------------------------------------------- 命令行

def waiting_packages(work_dir: Path, *statuses: str) -> List[str]:
    """还有强制目标没有交付的包，按台账顺序。"""
    from state_manager import load_state

    return list(dict.fromkeys(target.get("package") or "." for target in load_state(work_dir)["required_targets"]
                              if target.get("status") in (statuses or ("pending", "in_progress"))))


def manage_state(work_dir: Path, *arguments: str) -> None:
    subprocess.run([sys.executable, "-B", str(_SCRIPTS / "state_manager.py"), *arguments, "--work-dir", str(work_dir)], check=True, stdout=subprocess.DEVNULL)


def choose_package(work_dir: Path) -> Optional[str]:
    """先续上做了一半的包，没有再按优先级领取；都没有时返回 None。"""
    records = [load_json_dict(path) for path in (work_dir / "build" / "deliver").glob("*/delivery.json")]
    started = {record.get("package") for record in records if record.get("status") != "delivered"}
    waiting = waiting_packages(work_dir)
    unfinished = [package for package in waiting if package in started] or waiting_packages(work_dir, "in_progress")
    if not unfinished and waiting:
        manage_state(work_dir, "next-batch", "--max-parallel", "1")
        unfinished = waiting_packages(work_dir, "in_progress")
    return unfinished[0] if unfinished else None


def quick_verify(work_dir: Path) -> List[Dict[str, Any]]:
    """阶段 5 性能对比的完整参数：全部已交付入口一次测完，基线用负向标签下的原实现。"""
    from state_manager import default_project_root, load_state

    records = [load_json_dict(path) for path in sorted((work_dir / "build" / "deliver").glob("*/delivery.json"))]
    candidates = [item for record in records for item in record.get("candidates") or []]
    focused = [item for record in records for item in record.get("long_inputs") or []]
    go = (load_state(work_dir).get("asm_judgment_context") or {}).get("go_bin")
    return [action("quick-verify", "stage 5: once the repo gate has passed, run `plan9_verify_entries.py quick-verify` with these arguments. "
                   "The baseline runs without assembly: if the project skips a test or benchmark in that case, name the ones that run on both sides with "
                   "--tests and --benchmarks", arguments=[
        "--tree", str(default_project_root(work_dir)), "--go", str(go), *(part for item in candidates for part in ("--candidate", item)),
        *(part for item in focused for part in ("--long-input", item)),
        "--baseline-tags", BASELINE_TAG, "--output", str(work_dir / "build" / "verify" / "abba" / "final")], doc="plan9-diff-oracle.md")] if candidates else []


def generator_package(work_dir: Path, package: str) -> str:
    """包属于生成器路线时返回路线名，这类包不用本命令。"""
    from state_manager import load_state

    state = load_state(work_dir)
    decisions = state.get("decisions") or {}
    route = str((decisions.get("generator_route") or decisions.get("dep_generator_route") or {}).get("choice") or "")
    made = {str(target.get("generated_by") or "") for target in state["required_targets"] if (target.get("package") or ".") == package}
    return "avo" if route == "avo" and "avo" in made else ""


@contextmanager
def exclusive(work_dir: Path) -> Iterator[None]:
    """同一工作目录同时只允许一个调用：状态文件是整体改写的，并行登记会互相覆盖。进程退出后锁自动释放。"""
    import fcntl

    path = work_dir / "build" / "deliver" / ".lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("another plan9_deliver.py run is using this work dir; wait for it to finish, packages are delivered one at a time") from None
        yield


def baseline_actions(work_dir: Path, project_root: Path) -> List[Dict[str, Any]]:
    """全仓构建没有跑过、没有通过或依赖已变时，先补跑：在编译不过的项目上迁移，后面的失败分不清来源。"""
    from build_receipts import baseline_command, missing_baselines
    from state_manager import load_state

    missing = missing_baselines(work_dir, project_root)
    go = str((load_state(work_dir).get("asm_judgment_context") or {}).get("go_bin") or "go")
    return [action("run-baseline", "no package is migrated before both whole-module builds pass. Run `commands` in this order and handle a failure as its "
                   "`next_action` says; `ready` comes after the cgo and build-tag adaptation of stage 4", missing=dict(missing),
                   commands=[baseline_command(phase, work_dir, project_root, go) for phase, _ in missing], doc="plan9-deliver.md")] if missing else []


def cmd_run(args: argparse.Namespace) -> Dict[str, Any]:
    from state_manager import default_project_root

    work_dir = args.work_dir.resolve()
    package = Path(args.package).as_posix() if args.package else choose_package(work_dir)
    if package is None:
        return {"status": "idle", "detail": "no package is waiting for ARM64 assembly; continue with stage 5", "next": quick_verify(work_dir)}
    if generator_package(work_dir, package):
        raise ValueError(f"package {package} is regenerated by avo; follow source-migration-scan/references/avo-generation.md")
    baselines = baseline_actions(work_dir, Path(args.project_root or default_project_root(work_dir)).resolve())
    if baselines:
        return {"status": "action-needed", "package": package, "next": baselines, "then": "rerun the same command"}
    manage_state(work_dir, "phase", "--phase", "4", "--event", "start")
    result = Delivery(work_dir, package, args).run()
    result["remaining_packages"] = [name for name in waiting_packages(work_dir) if name != package]
    if result.get("next") and {item["action"] for item in result["next"]} <= {"review-probe", "sign-off"}:
        # 入口都已登记，只差探测函数的证据：性能对比不等它。
        result["then"] = "the entries of this package are registered: go on with the other work, then settle the probe and rerun the same command"
        if not result["remaining_packages"]:
            result["next"] = [*result["next"], *quick_verify(work_dir)]
    elif result["status"] == "action-needed":
        result["then"] = "rerun the same command"
    elif result["status"] == "delivered" and result["remaining_packages"]:
        result["then"] = "rerun without --package for the next package"
    elif result["status"] == "delivered":
        result.update(then="continue with stage 5", next=[*result.get("next", []), *quick_verify(work_dir)])
    return result


def main() -> int:
    """命令行入口：`run` 处理一个包，标准输出只有一份 JSON，进度写标准错误。"""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="deliver one package; rerun after handling the items in `next`")
    run.add_argument("--work-dir", required=True, type=Path)
    run.add_argument("--package", help="project-relative package directory, `.` for the root (default: the package in progress, else the next one)")
    run.add_argument("--project-root", type=Path, help="working copy (default: the one recorded in reports/source_baseline.json)")
    run.add_argument("--reference", action="append", default=[], metavar="ENTRY=FUNCTION",
                     help="Go function in the package that computes the same thing as the entry (repeatable, remembered)")
    run.add_argument("--reference-tags", action="append", default=[], help="build tag that selects the Go reference (repeatable, remembered)")
    run.add_argument("--march", help=f"features the library kernels may use (default: {DEFAULT_MARCH}, remembered)")
    run.add_argument("--in-place", action="store_true", help="callers pass the same buffer for input and output (remembered)")
    run.add_argument("--cutoff", action="append", default=[], metavar="ENTRY[=[PARAMETER:]LENGTH]",
                     help="send inputs shorter than LENGTH to the Go implementation. Without this option the length is measured on this machine; "
                          "PARAMETER names the argument that holds the length when it is not the first slice (repeatable, remembered)")
    run.add_argument("--long-input", action="append", default=[], metavar="ENTRY=REASON",
                     help="this entry only processes bulk data such as checksums or compression, so short inputs are reported but not optimised (repeatable, remembered)")
    run.add_argument("--clang", help="Clang to use (default: the one found by preflight)")
    run.add_argument("--refresh", action="store_true", help="forget earlier results of this package; the plan and C sources are kept")
    args = parser.parse_args()
    if any("=" not in item for item in args.reference):
        parser.error("--reference expects ENTRY=FUNCTION")
    if any(not re.fullmatch(r"\w+=.*\S.*", item) for item in args.long_input):
        parser.error("--long-input expects ENTRY=REASON")
    if any(not re.fullmatch(r"\w+(?:=(?:\w+:)?\d+|=[A-Za-z_]\w*:)?", item) for item in args.cutoff):
        parser.error("--cutoff expects ENTRY, ENTRY=LENGTH, ENTRY=PARAMETER: or ENTRY=PARAMETER:LENGTH")
    try:
        if not (args.work_dir / "reports" / "migration_state.json").is_file():
            raise ValueError(f"{args.work_dir} has no reports/migration_state.json; finish stages 1 to 3 first")
        with exclusive(args.work_dir.resolve()):
            result = cmd_run(args)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        result = {"status": "error", "message": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return EXIT_CODES[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
