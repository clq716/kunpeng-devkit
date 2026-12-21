#!/usr/bin/env python3
"""Plan 9 ARM64 三库资产（原子库 / 算子库 / 优化库）的数据驱动注册、校验与匹配器。"""

import argparse
from collections import defaultdict
from functools import lru_cache
import csv
import json
from pathlib import Path
import re
import sys
import os as _os
import sys as _sys
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

if str(Path(__file__).resolve().parent) not in _sys.path:
    _sys.path.insert(0, str(Path(__file__).resolve().parent))
from analyzer_common import (  # noqa: E402
    ANALYSIS_ASSETS_DIR,
    C_SLICE_MODES,
    ensure_import_paths,
    strip_c_style_comments,
    word_abi_types,
)
from plan9_isa import COUNTER_READS, CPU_QUERIES  # noqa: E402

ensure_import_paths()

PLATFORM_REVIEW = "review-platform"
CONTROL_FLOW_REVIEW = "review-control-flow"
ADDRESS_REVIEW = "review-symbol-address"
REVIEW_ROUTES = frozenset((PLATFORM_REVIEW, CONTROL_FLOW_REVIEW, ADDRESS_REVIEW))
BANNED_REPO_TOKENS = ("klauspost", "cespare", "bytedance", "minio")
REQUIRED_SCHEMA_VERSION = 1
# applicability 声明允许的键：资产用它写明适用条件，脚本逐项核对，缺证据时按证据不足处理。
APPLICABILITY_KEYS = frozenset({
    "requires_isa", "requires_operations", "conflict_operations", "operations", "requires_patterns",
    "table_elem_bits", "requires_facts", "requires_any", "requires_observable", "coverage", "forbids",
})
# 骨架至少须声明一个站点条件。只有名称、ISA、操作类别或排除条件不能证明适用。
CHECKABLE_KEYS = frozenset({"table_elem_bits", "requires_facts", "requires_any", "requires_patterns"})
# 函数级可观察条件：由出口分析与结果写回核对，摘要没带这些事实时按证据不足处理。
OBSERVABLE_CHECKS = {
    "all-exits-return": "every normal exit must write every ABI result",
    "bool-result": "every result must be a boolean written only as 0 or 1",
    "readable-margin": "the readable margin past the scan bound must be known",
    "aliasing": "the input and output buffers must not alias",
}
# 名称、别名、ISA、常量与指令只用于召回；整核直用还必须有数据流事实证明算法类别。
SEMANTIC_EVIDENCE = "semantic evidence: a name match needs operation facts from data flow; names, ISA and constants only recall"
OPERATION_EVIDENCE = "operation evidence: no extracted operation proves the algorithm category; names, ISA and constants only recall"
EXIT_EVIDENCE = "exits: per-exit return writes were not analyzed"
# 原语在匹配中的角色只来自声明：managed-region 参与自动绑定和冲突裁决，advisory-inline 只提示已核对的站点。
MANAGED_REGION, ADVISORY_INLINE = "managed-region", "advisory-inline"
BINDING_ROLES = (MANAGED_REGION, ADVISORY_INLINE)
# 切片外的值使用者里，这个记号表示调用方经返回值观察到该值。
OBSERVED_BY_CALLER = "@caller"
# 静态 IR 把向量寄存器及其别名归并为 Z<序号> 单元；标量寄存器、标志和内存值没有这个前缀。
_VECTOR_UNIT = re.compile(r"Z\d+")
# 向量写入的位段状态。written 由本操作确定，其余三种在仍被观察时阻断绑定。
_VECTOR_STATES = ("written", "preserve", "zero", "unknown")
_VECTOR_REASONS = {"preserve": "upper-bits-live", "zero": "zeroed-upper-live", "unknown": "vector-write-unknown"}


def default_assets_dir() -> Optional[Path]:
    """返回可选 L4 目标映射资产根目录；未设置 `PLAN9_TARGET_ASSETS` 且默认位置不存在时返回 `None`。"""
    env = _os.environ.get("PLAN9_TARGET_ASSETS", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    candidate = ANALYSIS_ASSETS_DIR.parent / "plan9-arm64"
    return candidate.resolve() if candidate.is_dir() else None


def resolve_target_assets(target_assets: Optional[Path] = None) -> Optional[Path]:
    """解析可选 L4 目标映射资产目录。显式传参优先，其次 `PLAN9_TARGET_ASSETS`，均未提供返回 `None`。"""
    if target_assets is not None:
        path = Path(target_assets).expanduser().resolve()
        if not path.is_dir():
            raise FileNotFoundError(f"目标映射资产目录不存在: {path}")
        return path
    return default_assets_dir()


def empty_registry() -> Dict[str, Any]:
    """返回空的 L4 目标映射资产表，供无 `--target-assets` 的纯分析模式使用。"""
    return {
        "base_dir": "",
        "atoms": {
            "isa_mapping_csv": None,
            "isa_mapping_rows": 0,
            "primitives": {},
            "abi_patterns": {},
        },
        "operators": {},
        "optimizations": {
            "kernels": {},
            "skeletons": {},
            "playbooks": {},
            "backlog_md": None,
        },
    }


def _load_json(path: Path) -> Any:
    """严格读取并解析单个 UTF-8 JSON 文件。"""
    return json.loads(path.read_text(encoding="utf-8"))


def _parse_int_literal(raw: Any) -> Optional[int]:
    """将整型或十六进制/十进制整数字符串（可带 u/l 后缀）解析为 int，排除 bool。"""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if not isinstance(raw, str):
        return None
    s = raw.strip().rstrip("uUlL")
    try:
        return int(s, 0)
    except ValueError:
        return None


def _count_csv_rows(csv_path: Path) -> int:
    """统计 CSV 除表头外的数据行数；文件不存在时返回 0。"""
    if not csv_path.is_file():
        return 0
    with csv_path.open("r", encoding="utf-8", errors="ignore", newline="") as f:
        rows = list(csv.reader(f))
    return max(0, len(rows) - 1)


def _load_json_entries(
    directory: Path,
    base: Path,
    *,
    subdir_meta: bool = False,
    path_key: str = "_path",
    tolerate_errors: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """按目录扫描 `*.json` 或 `<subdir>/meta.json` 并按 `id` 建索引，消除重复目录遍历。"""
    entries: Dict[str, Dict[str, Any]] = {}
    if not directory.is_dir():
        return entries
    if subdir_meta:
        targets = [
            (sub / "meta.json", sub if path_key == "_dir" else sub / "meta.json")
            for sub in sorted(directory.iterdir())
            if sub.is_dir() and (sub / "meta.json").is_file()
        ]
    else:
        targets = [(jf, jf) for jf in sorted(directory.glob("*.json"))]
    for json_file, rel_target in targets:
        try:
            doc = _load_json(json_file)
        except (OSError, ValueError):
            if tolerate_errors:
                continue
            raise
        if isinstance(doc, dict) and doc.get("id"):
            doc[path_key] = str(rel_target.relative_to(base))
            entries[doc["id"]] = doc
    return entries


def load_registry(assets_dir: Optional[Path] = None, tolerate_errors: bool = False) -> Dict[str, Any]:
    """加载三库全部元数据（原子、算子与优化项）；未指定目标资产库时返回空注册表。"""
    resolved = resolve_target_assets(assets_dir)
    if resolved is None:
        return empty_registry()
    base = resolved
    atoms_dir = base / "atoms"
    ops_dir = base / "operators"
    opt_dir = base / "optimizations"

    isa_csv = atoms_dir / "isa-mapping.csv"
    primitives = _load_json_entries(atoms_dir / "primitives", base, tolerate_errors=tolerate_errors)
    abi_patterns = _load_json_entries(
        atoms_dir / "abi-patterns", base, subdir_meta=True, path_key="_path", tolerate_errors=tolerate_errors
    )
    kernels = _load_json_entries(
        opt_dir / "kernels", base, subdir_meta=True, path_key="_dir", tolerate_errors=tolerate_errors
    )
    skeletons = _load_json_entries(
        opt_dir / "skeletons", base, subdir_meta=True, path_key="_dir", tolerate_errors=tolerate_errors
    )

    playbooks: Dict[str, Dict[str, Any]] = {}
    pb_idx = opt_dir / "playbooks" / "index.json"
    if pb_idx.is_file():
        try:
            pb_doc = _load_json(pb_idx)
        except (OSError, ValueError):
            if not tolerate_errors:
                raise
            pb_doc = {}
        if isinstance(pb_doc, dict):
            for pb in pb_doc.get("playbooks", []):
                if isinstance(pb, dict) and pb.get("id"):
                    pb["_path"] = f"optimizations/playbooks/{pb.get('file', '')}"
                    playbooks[pb["id"]] = pb

    operators = _load_json_entries(ops_dir, base, tolerate_errors=tolerate_errors)

    return {
        "base_dir": str(base),
        "atoms": {
            "isa_mapping_csv": str(isa_csv.relative_to(base)) if isa_csv.is_file() else None,
            "isa_mapping_rows": _count_csv_rows(isa_csv),
            "primitives": primitives,
            "abi_patterns": abi_patterns,
        },
        "operators": operators,
        "optimizations": {
            "kernels": kernels,
            "skeletons": skeletons,
            "playbooks": playbooks,
            "backlog_md": "optimizations/BACKLOG.md" if (opt_dir / "BACKLOG.md").is_file() else None,
        },
    }


def collect_magic_constants(registry: Dict[str, Any]) -> Dict[int, str]:
    """汇总算子库与调优手册中声明的全部魔数常量，返回 `{整数值: 语义说明}`。"""
    table: Dict[int, str] = {}
    sources: List[Dict[str, Any]] = list((registry.get("operators") or {}).values())
    sources.extend((registry.get("optimizations") or {}).get("playbooks", {}).values())
    for item in sources:
        rules = item.get("match_rules") or {}
        mc = rules.get("magic_constants") or {}
        if not isinstance(mc, dict):
            continue
        for raw_val, meaning in mc.items():
            ival = _parse_int_literal(raw_val)
            if ival is not None and isinstance(meaning, str) and meaning:
                table.setdefault(ival, meaning)
    return table


def split_identifier(name: str) -> List[str]:
    """把标识符拆成小写词：驼峰、字母与数字切换、非字母数字处均为词边界，连续大写视为缩写词。"""
    words: List[str] = []
    current: List[str] = []
    for index, char in enumerate(name):
        if not char.isalnum():
            if current:
                words.append("".join(current))
                current = []
            continue
        if current:
            previous = name[index - 1]
            acronym_end = (
                previous.isupper() and char.isupper() and index + 1 < len(name) and name[index + 1].islower()
            )
            boundary = (
                (previous.islower() or previous.isdigit()) and char.isupper()
                or previous.isalpha() and char.isdigit()
                or previous.isdigit() and char.isalpha()
                or acronym_end
            )
            if boundary:
                words.append("".join(current))
                current = []
        current.append(char.lower())
    if current:
        words.append("".join(current))
    return words


class _Words:
    """标识符只拼接一次。短词必须在词尾结束，长词允许从词首起的前缀。"""

    def __init__(self, words):
        self.text = "".join(words)
        self.starts = defaultdict(list)
        self.ends = set()
        pos = 0
        for word in words:
            if word:
                self.starts[word[0]].append(pos)
                pos += len(word)
                self.ends.add(pos)

    def contains(self, wanted):
        if not wanted:
            return False
        for start in self.starts.get(wanted[0], ()):
            if self.text.startswith(wanted, start):
                end = start + len(wanted)
                if (len(wanted) >= 4 or end in self.ends
                        or end + 1 in self.ends and self.text[end] == "s"):
                    return True
        return False


def token_in_words(token, words):
    """只从词边界起算。ans 不匹配 Huffmans，crc32c 匹配 UpdateCRC32C。"""
    index = words if isinstance(words, _Words) else _Words(words)
    return index.contains(str(token).strip().lower())


@lru_cache(maxsize=1024)
def _alias_parts(alias):
    return tuple(part for part in re.split(r"[^A-Za-z0-9]+", alias.lower()) if part)


def _token_hits(tokens: Any, words: _Words) -> List[str]:
    return [str(token) for token in (tokens or []) if token_in_words(str(token), words)]


def alias_in_words(alias: str, words: _Words) -> bool:
    """判断算子别名是否命中标识符：别名的每个词段都要作为完整词出现。"""
    parts = _alias_parts(alias)
    return bool(parts) and all(token_in_words(part, words) for part in parts)


# ---------------------------------------------------------------------------
# Go 签名：按类型语法解析并比较参数、返回值，供整核适用性检查使用。
# ---------------------------------------------------------------------------

class _SignatureError(ValueError):
    """Go 签名文本不符合类型语法。"""


_TYPE_TOKEN = re.compile(r"\s*(<-|\.\.\.|[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*|\d+|[()\[\]{},*])")
_TYPE_KEYWORDS = frozenset({"func", "map", "chan", "interface", "struct"})
_TYPE_ALIASES = {"byte": "uint8", "rune": "int32"}
_DELIMITERS = frozenset({")", "]", "}", "{", ",", ";"})


class _TypeReader:
    """按 Go 类型语法读取记号，产出与书写方式无关的规范化类型文本。"""

    def __init__(self, text: str = "", tokens: Optional[List[str]] = None):
        self.tokens = list(tokens or [])
        position = 0
        while tokens is None and text[position:].strip():
            match = _TYPE_TOKEN.match(text, position)
            if not match or not match.group(1):
                raise _SignatureError(f"unexpected {text[position:position + 12]!r}")
            self.tokens.append(match.group(1))
            position = match.end()
        self.index = 0

    def peek(self) -> Optional[str]:
        return self.tokens[self.index] if self.index < len(self.tokens) else None

    def peek_at(self, offset: int) -> Optional[str]:
        index = self.index + offset
        return self.tokens[index] if 0 <= index < len(self.tokens) else None

    def take(self, expected: Optional[str] = None) -> str:
        token = self.peek()
        if token is None or (expected is not None and token != expected):
            raise _SignatureError(f"expected {expected!r}, found {token!r}")
        self.index += 1
        return token

    def type(self, variadic: bool = True) -> str:
        token = self.peek()
        if token is None:
            raise _SignatureError("missing type")
        if token == "...":
            if not variadic:
                raise _SignatureError("... outside a parameter list")
            self.take()
            return "..." + self.type(variadic=False)
        if token == "*":
            self.take()
            return "*" + self.type(variadic=False)
        if token == "[":
            self.take()
            if self.peek() == "]":
                self.take()
                return "[]" + self.type(variadic=False)
            length = self.take()
            self.take("]")
            return f"[{length}]" + self.type(variadic=False)
        if token == "map":
            self.take()
            self.take("[")
            key = self.type(variadic=False)
            self.take("]")
            return f"map[{key}]{self.type(variadic=False)}"
        if token == "<-":
            self.take()
            self.take("chan")
            return "<-chan " + self.type(variadic=False)
        if token == "chan":
            self.take()
            if self.peek() == "<-":
                self.take()
                return "chan<- " + self.type(variadic=False)
            return "chan " + self.type(variadic=False)
        if token == "func":
            self.take()
            self.take("(")
            params = self.list(")")
            results = ""
            if self.peek() == "(":
                self.take()
                results = "(" + self.list(")") + ")"
            elif self.peek() is not None and self.peek() not in _DELIMITERS:
                results = self.type(variadic=False)
            return f"func({params}){results}"
        if token in ("interface", "struct"):
            self.take()
            self.take("{")
            depth, body = 1, []
            while depth:
                inner = self.take()
                if inner == "{":
                    depth += 1
                elif inner == "}":
                    depth -= 1
                    if not depth:
                        break
                body.append(inner)
            return token + "{" + ",".join(body) + "}"
        if token in _TYPE_KEYWORDS or not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", token):
            raise _SignatureError(f"unexpected {token!r}")
        self.take()
        return _TYPE_ALIASES.get(token, token)

    def list(self, closer: str) -> str:
        """读取逗号分隔的参数或结果列表，返回只含类型的规范化文本。

        Go 规定同一列表要么全部带名字要么全部不带：先判断是否带名字，再让单独出现的名字沿用其后第一个类型。
        """
        items: List[List[str]] = [[]]
        depth = 0
        while True:
            token = self.peek()
            if token is None:
                raise _SignatureError("unterminated list")
            if depth == 0 and token == closer:
                break
            self.take()
            if token in ("(", "[", "{"):
                depth += 1
            elif token in (")", "]", "}"):
                depth -= 1
            if depth == 0 and token == ",":
                items.append([])
            else:
                items[-1].append(token)
        self.take(closer)
        items = [item for item in items if item]
        # 整体能解析成一个类型的条目是不带名字的参数；其余条目以名字开头，其类型取后续记号。
        named = any(not _is_whole_type(item) for item in items)
        types: List[str] = []
        pending = 0
        for item in items:
            if named and len(item) == 1:
                pending += 1
                continue
            typ = _whole_type(item[1:] if named else item)
            types.extend([typ] * (pending + 1))
            pending = 0
        if pending:
            raise _SignatureError("parameter without type")
        return ",".join(types)


def _whole_type(tokens: List[str]) -> str:
    """把一段记号整体解析为类型，剩余记号或语法不符时抛 `_SignatureError`。"""
    reader = _TypeReader(tokens=tokens)
    typ = reader.type(variadic=True)
    if reader.index != len(reader.tokens):
        raise _SignatureError("trailing tokens after type")
    return typ


def _is_whole_type(tokens: List[str]) -> bool:
    try:
        _whole_type(tokens)
    except _SignatureError:
        return False
    return True


_NAME_KEYWORDS = _TYPE_KEYWORDS | {"select", "interface"}


def _is_identifier(token: Optional[str]) -> bool:
    """判断记号是否为可作函数名的标识符；类型关键字不算。"""
    return token is not None and token not in _NAME_KEYWORDS and bool(re.fullmatch(r"[A-Za-z_]\w*", token))


def parse_go_signature(text: Any) -> Optional[Dict[str, Any]]:
    """解析 `func Name(params) results` 文本，返回函数名与规范化参数、返回类型列表；无法唯一解析时返回 None。"""
    if not isinstance(text, str) or not text.strip().startswith("func"):
        return None
    try:
        reader = _TypeReader(text)
        reader.take("func")
        name, params, group = "", [], ""
        if reader.peek() == "(":
            reader.take()
            group = reader.list(")")
            # 第一个括号组之后紧跟"标识符 + 左括号"时它是接收者；否则它就是省略函数名签名的参数表。
            if _is_identifier(reader.peek()) and reader.peek_at(1) == "(":
                name = reader.take()
                reader.take("(")
                params = reader.list(")")
            else:
                params = group
        elif _is_identifier(reader.peek()):
            name = reader.take()
            if reader.peek() != "(":
                return None
            reader.take("(")
            params = reader.list(")")
        results = ""
        if reader.peek() == "(":
            reader.take()
            results = reader.list(")")
        elif reader.peek() is not None:
            results = reader.type(variadic=False)
        if reader.peek() not in (None, ";"):
            return None
        split = lambda types: types.split(",") if types else []
        return {"name": name, "params": split(params), "results": split(results)}
    except _SignatureError:
        return None


def compare_go_signatures(actual: Any, declared: Any) -> Dict[str, Any]:
    """比较两个 Go 签名的参数与返回值类型序列，给出 compatible / incompatible / unknown 及差异说明。"""
    mine, theirs = parse_go_signature(actual), parse_go_signature(declared)
    if not mine or not theirs:
        return {"verdict": "unknown", "differences": [], "detail": "signature missing or not a single Go signature"}
    differences = []
    for label, want, got in (
        ("parameter", theirs["params"], mine["params"]),
        ("result", theirs["results"], mine["results"]),
    ):
        if len(want) != len(got):
            differences.append(f"{label} count {len(got)} vs asset {len(want)}")
        for index, (expected, actual_type) in enumerate(zip(want, got)):
            if expected != actual_type:
                differences.append(f"{label} {index + 1} type {actual_type} vs asset {expected}")
    return {
        "verdict": "incompatible" if differences else "compatible",
        "differences": differences,
        "detail": "; ".join(differences) or "parameters and results match",
    }


# ---------------------------------------------------------------------------
# 声明式规则召回
# ---------------------------------------------------------------------------

def _collect_rule_reasons(
    rules: Dict[str, Any],
    name_words: _Words,
    name_l: str,
    fn_words: _Words,
    isa_tags: Set[str],
    amd64_signals: Set[str],
    magic_names: Set[str],
    opcodes: Set[str],
    has_simd: bool,
    loop_count: int,
    allow_signal_only: bool,
    aliases: Any = (),
) -> Optional[Tuple[List[str], List[str], bool]]:
    """按声明式规则收集正向命中原因，返回 `(原因列表, 魔数命中列表, 是否强特征命中)` 或 None。"""
    reasons: List[str] = []
    for alias in aliases or []:
        if alias_in_words(str(alias), name_words):
            reasons.append(f"alias:{alias}")
    magic_hits = [
        sub for sub in (rules.get("magic_constant_substrings") or [])
        if any(sub in m for m in magic_names)
    ]
    if magic_hits:
        reasons.append(f"magic:{','.join(magic_hits)}")

    isa_hits = [t for t in (rules.get("isa_tags_any") or []) if t in isa_tags]
    if isa_hits:
        reasons.append(f"isa:{','.join(isa_hits)}")

    op_hits = [op for op in (rules.get("opcodes_any") or []) if op.upper() in opcodes]
    if op_hits:
        reasons.append(f"opcode:{','.join(op_hits[:3])}")

    regex_hit = False
    for pat in rules.get("regex_any") or []:
        try:
            if re.search(pat, name_l, re.I):
                regex_hit = True
                reasons.append(f"regex:{pat}")
                break
        except re.error:
            pass

    tok_hits = _token_hits(rules.get("name_tokens"), name_words)
    if tok_hits:
        reasons.append(f"name:{','.join(tok_hits)}")

    soft_hits: List[str] = []
    if has_simd or loop_count > 0:
        soft_hits = _token_hits(rules.get("soft_name_tokens_with_simd_or_loop"), name_words)
        if soft_hits:
            reasons.append(f"soft:{','.join(soft_hits)}")

    for pair in rules.get("require_all_tokens") or rules.get("also_if_all_in_name") or []:
        if pair and all(token_in_words(str(p), name_words) for p in pair):
            reasons.append(f"pair:{'+'.join(pair)}")

    req_magic_or_name = rules.get("require_magic_or_name_tokens") or []
    if req_magic_or_name:
        if not (magic_hits or _token_hits(req_magic_or_name, name_words)):
            return None
        fn_gate = rules.get("fn_name_tokens_or_suffix") or {}
        if fn_gate:
            fn_tok_ok = bool(_token_hits(fn_gate.get("tokens"), fn_words))
            joined = fn_words.text if isinstance(fn_words, _Words) else "".join(fn_words)
            fn_sfx_ok = any(joined.endswith(str(s).lower().lstrip("_")) for s in (fn_gate.get("suffixes") or []))
            if not (fn_tok_ok or fn_sfx_ok):
                return None
            reasons.append("fn-gate")

    if allow_signal_only:
        sig_hits = [s for s in (rules.get("amd64_signals_any") or []) if s in amd64_signals]
        if sig_hits:
            reasons.append(f"signal:{','.join(sig_hits)}")

    if not reasons:
        return None
    strong = bool(
        magic_hits or tok_hits or soft_hits or isa_hits or op_hits or regex_hit
        or req_magic_or_name or any(r.startswith(("pair:", "alias:")) for r in reasons)
    )
    return reasons, magic_hits, strong


def _is_rule_excluded(
    rules: Dict[str, Any],
    name_words: _Words,
    fn_words: _Words,
    isa_tags: Set[str],
    magic_names: Set[str],
    magic_hits: List[str],
    reasons: List[str],
) -> bool:
    """检查函数特征是否命中规则中的负向排除条件（含 LZ77 仅 CRC32 标签特例）。"""
    excl_magic = any(sub in m for sub in (rules.get("exclude_magic_substrings") or []) for m in magic_names)
    excl_isa = any(t in isa_tags for t in (rules.get("exclude_isa_tags") or []))
    excl_fn = bool(_token_hits(rules.get("exclude_fn_tokens"), fn_words))
    excl_name = bool(_token_hits(rules.get("exclude_name_tokens"), name_words))

    # LZ77 类函数里仅出现 CRC32 指令标签时不误判为独立 CRC32 校验算子。
    excl_only_crc = rules.get("exclude_name_if_only_crc32_tag") or []
    if excl_only_crc and _token_hits(excl_only_crc, name_words):
        if not [r for r in reasons if r != "isa:CRC32"]:
            return True

    if excl_magic or excl_isa or excl_fn:
        return True
    if excl_name and not (magic_hits and rules.get("magic_bypasses_exclude")):
        return True
    return False


def _eval_match_rules(
    rules: Dict[str, Any],
    name_words: _Words,
    name_l: str,
    fn_words: _Words,
    isa_tags: Set[str],
    amd64_signals: Set[str],
    magic_names: Set[str],
    opcodes: Set[str],
    has_simd: bool,
    loop_count: int,
    allow_signal_only: bool = True,
    aliases: Any = (),
) -> Tuple[bool, int, List[str]]:
    """根据声明式 `match_rules` 评估单个算子或手册是否命中，返回 `(命中, 分数, 原因)`。"""
    if not rules and not aliases:
        return False, 0, []
    collected = _collect_rule_reasons(
        rules, name_words, name_l, fn_words, isa_tags, amd64_signals, magic_names, opcodes,
        has_simd, loop_count, allow_signal_only, aliases,
    )
    if collected is None:
        return False, 0, []
    reasons, magic_hits, strong = collected
    if _is_rule_excluded(rules, name_words, fn_words, isa_tags, magic_names, magic_hits, reasons):
        return False, 0, []
    base_prio = int(rules.get("priority", 50))
    score = base_prio + (50 if magic_hits else 0) + (20 if strong else -30)
    return True, score, reasons


def _show(value: Any) -> str:
    """把站点属性值渲染成一行文本，供冲突说明引用。"""
    if isinstance(value, list):
        return "[" + ", ".join(_show(item) for item in value) + "]"
    if value is None:
        return "unknown"
    if value is True:
        return "true"
    if value is False:
        return "false"
    return str(value)


def _value_matches(value: Any, expected: Any) -> bool:
    """同一站点的观测须一致；不能用混合方向、混合位宽或布尔值冒充整数。"""
    if isinstance(value, list):
        return bool(value) and all(_value_matches(item, expected) for item in value)
    if isinstance(expected, dict):
        return (type(value) is int and _valid_range(expected)
                and expected["min"] <= value <= expected.get("max", value))
    return type(value) is type(expected) and value == expected


def _valid_range(value: Dict[str, Any]) -> bool:
    return (set(value) in ({"min"}, {"min", "max"}) and all(type(n) is int for n in value.values())
            and value["min"] <= value.get("max", value["min"]))


def _known(value: Any) -> bool:
    if isinstance(value, list):
        return bool(value) and all(_known(item) for item in value)
    return value not in (None, "", "unknown")


def strip_c_comments(text: str) -> str:
    """去掉行注释与可跨行的块注释。"""
    return strip_c_style_comments(text)


def skeleton_functions(header: Path, meta: Dict[str, Any]) -> Tuple[Set[str], Set[str]]:
    """收集头文件内的定义名和可绑定入口，实际引用仍由 Clang 的定义和声明链证明。"""
    text = re.sub(r"__attribute__\s*\(\([^)]*\)\)", "", strip_c_comments(header.read_text(encoding="utf-8")))
    names = set(re.findall(r"\b([A-Za-z_]\w*)\s*\([^;{}]*\)\s*\{", text))
    names -= {"while", "for", "if", "switch", "return", "sizeof", "defined"}
    if "entry_points" not in meta and "entry_contracts" not in meta:
        return names, names
    entries = meta.get("entry_points")
    if (not isinstance(entries, list) or not entries
            or not all(isinstance(x, str) and x in names for x in entries)
            or len(entries) != len(set(entries))):
        raise ValueError(f"{header}: entry_points must name distinct functions defined in the header")
    if "entry_contracts" in meta:
        _entry_contracts(meta)
    return names, set(entries)


def loop_alignment(meta: Dict[str, Any]) -> Optional[int]:
    """内核档位或直调骨架可单独请求循环对齐。缺省时沿用编译器入口配置。"""
    if "align_loops" in meta and (type(meta["align_loops"]) is not int or meta["align_loops"] not in (1, 16, 32, 64)):
        raise ValueError(f"{meta.get('id')}: direct entry align_loops must be 1, 16, 32 or 64")
    return meta.get("align_loops")


def entry_review(meta: Dict[str, Any]) -> str:
    """骨架与内核可省略调用条件。声明时必须提供非空说明。"""
    review = meta.get("entry_review")
    if "entry_review" in meta and (not isinstance(review, str) or not review.strip()):
        raise ValueError(f"{meta.get('id')}: entry_review must describe the remaining caller checks")
    return review or ""


def _entry_contracts(meta: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """单站点直调入口以位宽和宿主签名选择。声明缺项或重叠时不能任取一个入口。"""
    entry_review(meta)
    if meta.get("entry_flow", "straight-line") not in ("straight-line", "retry-on-failure"):
        raise ValueError(f"{meta.get('id')}: unknown direct entry_flow")
    loop_alignment(meta)
    contracts = meta.get("entry_contracts")
    if (not isinstance(contracts, dict) or not contracts or set(contracts) != set(meta.get("entry_points") or [])
            or not all(isinstance(item, dict) and type(item.get("width")) is int and item["width"] > 0
                       and parse_go_signature(item.get("go_sig")) for item in contracts.values())):
        raise ValueError(f"{meta.get('id')}: entry_contracts must provide widths and Go signatures for all entry_points")
    # 同位宽的不同声明必须逐一登记独立实现。不得用同一声明覆盖两份实现。
    by_width, groups = {}, {}
    for item in contracts.values():
        width, group = item["width"], item.get("independent_group")
        if "independent_group" in item and (not isinstance(group, str) or not group.strip()
                                            or groups.setdefault(group, width) != width):
            raise ValueError(f"{meta.get('id')}: entry_contracts independent_group needs a single width")
        siblings = by_width.setdefault(width, [])
        for other in siblings:
            if (not group or other.get("independent_group") != group
                    or compare_go_signatures(other["go_sig"], item["go_sig"])["verdict"] != "incompatible"):
                raise ValueError(f"{meta.get('id')}: entry_contracts need distinct widths or grouped distinct signatures")
        siblings.append(item)
    return contracts


def primitive_entry(registry: Dict[str, Any], asset: str) -> Optional[Dict[str, Any]]:
    """按 `头文件.函数名` 返回原语函数的声明。"""
    header, _, name = str(asset).partition(".")
    manifest = ((registry.get("atoms") or {}).get("primitives") or {}).get(header) or {}
    return next((f for f in manifest.get("functions") or [] if f.get("name") == name), None)


def binding_role(entry: Optional[Dict[str, Any]]) -> str:
    """返回原语函数声明的角色，缺省为 managed-region；写错的角色不得静默当作受管绑定。"""
    role = (entry or {}).get("binding_role", MANAGED_REGION)
    if role not in BINDING_ROLES:
        raise ValueError(f"invalid binding_role {role!r}: expected one of {', '.join(BINDING_ROLES)}")
    return role


def _observed(site: Dict[str, Any]) -> bool:
    """操作类别本身不能证明站点存在，须能回查指令。"""
    evidence = site.get("evidence")
    return (site.get("certainty", "observed") in ("observed", "proven") and isinstance(evidence, list) and bool(evidence)
            and all(isinstance(item, str) and _known(item) for item in evidence))


def _site_facts(facts: List[Dict[str, Any]], scope: Set[str]) -> List[Dict[str, Any]]:
    """取资产声明覆盖的操作对应的站点；没有声明覆盖范围时取全部事实。"""
    return [fact for fact in facts if not scope or str(fact.get("operation")) in scope]


def _at_site(fact: Dict[str, Any]) -> str:
    name = str(fact.get("site_id") or f"{fact.get('operation')}@?")
    return f"{name} ({fact['combine']})" if "combine" in fact else name


def _observable_verdict(name: str, observable: Dict[str, Any]) -> Optional[bool]:
    """核对一项函数级可观察条件：True 满足，False 冲突，None 证据不足。"""
    if name == "all-exits-return":
        return observable.get("all_exits_return")
    if name == "bool-result":
        if not observable.get("frame_complete"):
            return None
        results = observable.get("results") or []
        if not results or any(item.get("type") != "bool" for item in results):
            return False
        stores = [store for items in (observable.get("result_values") or {}).values() for store in items]
        if not stores:
            return None
        if any(store.get("constant") is None for store in stores):
            return None
        return all(store["constant"] in (0, 1) for store in stores)
    return observable.get(name.replace("-", "_"))


def _evaluate_constraints(
    spec: Dict[str, Any],
    fn_info: Dict[str, Any],
    facts: List[Dict[str, Any]],
    isa_tags: Set[str],
) -> Dict[str, List[str]]:
    """对照资产声明的适用条件：返回已满足、冲突与证据缺失三类条目。

    条件按站点核对：`requires_facts` 要求声明范围内每个携带该属性的站点都满足，
    `requires_any` 要求至少有一个站点同时满足整组条件。汇总属性不参与判断，
    甲处的键宽不能替乙处的表宽作证。
    """
    operations = {str(fact.get("operation")) for fact in facts}
    passed, conflicts, unchecked = [], [], []
    for tag in spec.get("requires_isa") or []:
        (passed if tag in isa_tags else conflicts).append(f"isa:{tag}")
    for operation in spec.get("requires_operations") or []:
        (passed if operation in operations else conflicts).append(f"operation:{operation}" if operation in operations else f"operation:{operation} absent")
    for operation in spec.get("conflict_operations") or []:
        if operation in operations:
            conflicts.append(f"operation:{operation} present")
    scope = {str(operation) for operation in spec.get("requires_operations") or []} | {str(operation) for operation in spec.get("operations") or []}
    scoped = _site_facts(facts, scope)
    if not scoped or any(not _observed(site) for site in scoped):
        unchecked.append("operation evidence: missing or uncertain instruction references")
    required = set(spec.get("requires_patterns") or [])
    if required:
        # 必须落在同一处计算上，不能从其他循环借证据。
        proved = any(_observed(site) and required <= set(site.get("patterns") or []) for site in scoped)
        (passed if proved else unchecked).append("patterns:" + ",".join(sorted(required)))
    width = spec.get("table_elem_bits") or {}
    if width:
        # 缺失的位宽不能借用其他站点的证据。
        sites = [fact for fact in scoped if _known(fact.get("table_elem_bits"))
                 and isinstance(fact["table_elem_bits"], list)
                 and all(type(value) is int for value in fact["table_elem_bits"])]
        if not sites or len(sites) != len(scoped):
            unchecked.append("table_elem_bits")
        if sites:
            low, high = int(width.get("min", 0)), int(width.get("max", 1 << 62))
            narrow = sorted({value for fact in sites for value in fact["table_elem_bits"] if not low <= value <= high})
            if narrow:
                where = [fact.get("site_id") for fact in sites if set(narrow) & set(fact["table_elem_bits"])][:3]
                conflicts.append(
                    f"hash-indexed table width {narrow} bits vs asset requirement {width}" if not scope
                    else f"table width {narrow} bits at {where} vs asset requirement {width}"
                )
            else:
                passed.append(f"table_elem_bits:{sorted({value for fact in sites for value in fact['table_elem_bits']})}")
    for key, expected in (spec.get("requires_facts") or {}).items():
        # 没有提取到的属性（None 或字面量 unknown）记为待补证据，不算冲突。
        carriers = [fact for fact in scoped if _known(fact.get(key))]
        if len(carriers) != len(scoped) or not carriers:
            unchecked.append(f"fact:{key}")
        if not carriers:
            continue
        failing = [fact for fact in carriers if not _value_matches(fact[key], expected)]
        if failing:
            conflicts.extend(f"{key}: {_show(fact[key])} at {_at_site(fact)} vs asset requirement {_show(expected)}" for fact in failing[:4])
        else:
            passed.append(f"{key}:{_show(expected)}")
    for profile in spec.get("requires_any") or []:
        # 每组都要有一个完整匹配的站点。没有匹配时区分全部冲突和信息缺失。
        mismatches, possible = [], False
        for fact in scoped:
            if required and not required <= set(fact.get("patterns") or []):
                possible = True
                continue
            failures = [f"{key}: {_show(fact[key])} at {_at_site(fact)} vs asset requirement {_show(expected)}"
                        for key, expected in profile.items()
                        if _known(fact.get(key)) and not _value_matches(fact[key], expected)]
            if failures:
                mismatches.extend(failures)
            elif not all(_known(fact.get(key)) for key in profile):
                possible = True
            else:
                passed.append("any:" + ",".join(f"{key}={_show(expected)}" for key, expected in profile.items()))
                break
        else:
            if possible or not scoped:
                unchecked.append("any:" + ",".join(profile))
            else:
                conflicts.extend(mismatches[:4])
    for name in spec.get("requires_observable") or []:
        verdict = _observable_verdict(name, fn_info.get("observable") or {})
        if verdict is True:
            passed.append(f"observable:{name}")
        elif verdict is False:
            conflicts.append(f"observable: {OBSERVABLE_CHECKS.get(name, name)}")
        else:
            unchecked.append(f"observable:{name}")
    for feature in spec.get("forbids") or []:
        flags = {
            "gc-pointer-writes": bool(fn_info.get("gc_pointer_writes")),
            "calls": bool(fn_info.get("has_calls")),
            "indirect-jump": bool(fn_info.get("has_indirect_jump")),
        }
        if feature not in flags:
            conflicts.append(f"unknown applicability check {feature!r}")
        elif flags[feature]:
            conflicts.append(feature)
    return {"passed": passed, "conflicts": conflicts, "unchecked": unchecked}


def _dependency_conflicts(contract: Dict[str, Any], fn_info: Dict[str, Any]) -> List[str]:
    """对照契约声明的依赖形态与函数的控制流特征，列出结构上不可能吻合的情况。"""
    conflicts: List[str] = []
    loops = int(fn_info.get("natural_loop_count") or 0)
    dependency = str(contract.get("dependency") or "")
    if dependency == "early-exit" and not fn_info.get("has_early_exit"):
        conflicts.append("dependency: the kernel exits a loop early but the function has no loop with an early exit")
    elif dependency in {"independent-elements", "independent-lanes", "associative-reduction", "independent-entries"} and loops < 1:
        conflicts.append("dependency: the kernel loops over elements but the function has no loop")
    return conflicts


def _effects_conflicts(contract: Dict[str, Any], fn_info: Dict[str, Any], *, covered_call=False) -> List[str]:
    """对照算子契约的记忆效果与函数指纹，列出整核替换无法覆盖的可观察结果。"""
    conflicts: List[str] = []
    effects = str(contract.get("effects") or "")
    pattern = str(fn_info.get("mem_pattern") or "")
    writes = pattern in {"write-only", "read-write", "read-write-indexed", "pointer-writeback"}
    if effects in {"read-only", "no-memory-writes"} and writes:
        conflicts.append("function writes memory but the kernel is read-only")
    elif effects and effects not in {"read-only", "no-memory-writes"} and pattern and not writes:
        conflicts.append(f"function does not write memory but the kernel effect is {effects}")
    if fn_info.get("gc_pointer_writes"):
        conflicts.append("gc-pointer-writes: Go pointer fields must be written by the Go host")
    if fn_info.get("has_calls") and not covered_call:
        conflicts.append("calls: the function calls other assembly entries the kernel does not cover")
    conflicts.extend(_dependency_conflicts(contract, fn_info))
    return conflicts


def _evidence_level(reasons: List[str]) -> str:
    """按命中原因给语义证据分级：strong（魔数或数据流）、corroborated（名称且有指令特征佐证）、weak。"""
    kinds = {reason.split(":", 1)[0] for reason in reasons}
    if kinds & {"magic", "operation"}:
        return "strong"
    if kinds & {"name", "alias", "pair", "regex", "soft"} and kinds & {"isa", "opcode", "signal", "structure"}:
        return "corroborated"
    return "weak"


def _recommend_tiers(
    matched_kernel: Optional[Dict[str, Any]],
    matched_playbooks: List[str],
    isa_tags: Set[str],
    loop_count: int,
    insn_count: int,
    has_indirect_jump: bool,
) -> List[str]:
    """依据命中的内核元数据、手册与 ISA 特征推荐候选优化档位顺序。"""
    if matched_kernel:
        kmeta = matched_kernel.get("_kernel_meta") or {}
        order = list(kmeta.get("default_tier_order") or [])
        if order:
            return order
    has_simd = any(t in ("SSE", "AVX2", "AVX512") for t in isa_tags)
    if any(p in ("huffman-bitstream-decode", "multi-state-entropy-sequence") for p in matched_playbooks):
        return ["scalar", "neon"]
    if "AES_CRYPTO" in isa_tags or "CRC32" in isa_tags:
        return ["scalar+hw-ext", "neon"]
    if has_simd or (loop_count > 0 and insn_count > 25 and not has_indirect_jump):
        return ["scalar", "neon", "sve"]
    return ["scalar"]


Candidate = Tuple[int, str, Dict[str, Any], List[str]]


def _recall_operators(
    operators: Dict[str, Dict[str, Any]],
    name_words: _Words,
    name_l: str,
    fn_words: _Words,
    isa_tags: Set[str],
    amd64_signals: Set[str],
    magic_names: Set[str],
    opcodes: Set[str],
    has_simd: bool,
    loop_count: int,
    facts: List[Dict[str, Any]],
    pattern_kinds: Optional[Set[str]] = None,
) -> Tuple[List[Candidate], List[Candidate], List[Candidate]]:
    """按声明式规则与操作事实召回算子，归入 kernel / skeleton / contract 三类并按分数排序。"""
    buckets: Dict[str, List[Candidate]] = {"kernel": [], "skeleton": [], "contract": []}
    operations = {str(fact.get("operation")) for fact in facts}
    for oid, op in operators.items():
        family = str(op.get("family"))
        status = op.get("optimization_status")
        spec = op.get("applicability") or {}
        covered = _covered_operations(op)
        # 声明了冲突操作的资产也按该操作召回，让冲突以"不兼容"候选的形式出现在摘要里。
        if spec.get("conflict_operations"):
            covered.update(map(str, spec["conflict_operations"]))
        reasons: List[str] = [f"operation:{operation}" for operation in sorted(covered & operations)]
        reasons.extend(f"pattern:{kind}" for kind in sorted((pattern_kinds or set()) & set(spec.get("requires_patterns") or [])))
        evaluated = _eval_match_rules(
            op.get("match_rules") or {},
            name_words, name_l, fn_words, isa_tags, amd64_signals, magic_names, opcodes,
            has_simd, loop_count, allow_signal_only=(family == "skeleton"), aliases=op.get("aliases"),
        )
        if evaluated[0]:
            reasons[0:0] = evaluated[2]
        if not reasons:
            continue
        score = (evaluated[1] if evaluated[0] else int((op.get("match_rules") or {}).get("priority", 50))) + (
            40 if any(r.startswith("operation:") for r in reasons) else 0
        )
        if family in ("kernel", "skeleton") and status == "implemented":
            buckets[family].append((score, oid, op, reasons))
        elif status == "backlog":
            buckets["contract"].append((score, oid, op, reasons))
    for bucket in buckets.values():
        bucket.sort(key=lambda x: (-x[0], x[1]))
    return buckets["kernel"], buckets["skeleton"], buckets["contract"]


def _eval_playbooks(
    playbooks: Dict[str, Dict[str, Any]],
    name_words: _Words,
    name_l: str,
    fn_words: _Words,
    isa_tags: Set[str],
    amd64_signals: Set[str],
    magic_names: Set[str],
    opcodes: Set[str],
    has_simd: bool,
    loop_count: int,
) -> List[str]:
    """评估命中的领域调优手册，并补充 SIMD 函数的声明式兜底手册。"""
    pb_hits: List[str] = []
    for pid, pb in playbooks.items():
        ok, _, _ = _eval_match_rules(
            pb.get("match_rules") or {},
            name_words, name_l, fn_words, isa_tags, amd64_signals, magic_names, opcodes,
            has_simd, loop_count, allow_signal_only=False,
        )
        if ok:
            pb_hits.append(pid)
    if has_simd:
        for pid, pb in playbooks.items():
            if pid in pb_hits:
                continue
            excl_domains = set((pb.get("match_rules") or {}).get("fallback_when_simd_unless_domains") or [])
            if excl_domains and not any(d in pb_hits for d in excl_domains):
                pb_hits.append(pid)
    return pb_hits


def _exit_findings(observable: Dict[str, Any]) -> Dict[str, List[str]]:
    """核对每个正常出口是否写全结果槽、写回宽度是否越界；没有出口分析时记为证据不足。"""
    if "all_exits_return" not in observable:
        return {"checks": [], "conflicts": [], "unchecked": [EXIT_EVIDENCE]}
    conflicts = [
        f"exit {exit_['instruction']} returns without writing result `{name}`"
        for exit_ in observable.get("exits") or [] for name in exit_["missing"]
    ]
    conflicts.extend(
        f"result `{item['result']}` slot is {item['slot_bits']} bits but a return write stores {item['width_bits']} bits at {item['instruction']}"
        for item in observable.get("oversized") or []
    )
    unchecked = []
    if observable.get("all_exits_return") is False and not conflicts:
        conflicts.append("exits: not all normal exits return every ABI result")
    if type(observable.get("all_exits_return")) is not bool or not observable.get("exits"):
        unchecked.append(EXIT_EVIDENCE)
    if observable.get("frame_complete") is not True:
        unchecked.append("exits: the stack frame is incomplete, so the result slots are unknown")
    if observable.get("gap_count") or observable.get("analysis_gap_count"):
        unchecked.append("unresolved instruction or control flow effects prevent full replacement")
    if observable.get("tail_exits"):
        unchecked.append("exits: tail transfers leave the function without a static return write")
    return {"checks": [f"exits:{len(observable.get('exits') or [])} return"], "conflicts": conflicts, "unchecked": unchecked}


def _covered_operations(op: Dict[str, Any]) -> Set[str]:
    """资产声明自己实现的算法类别：operations、requires_operations 与语义契约里的 operation。"""
    spec = op.get("applicability") or {}
    covered = set(map(str, spec.get("operations") or ()))
    covered.update(map(str, spec.get("requires_operations") or ()))
    contract = op.get("semantic_contract") or {}
    if contract.get("operation"):
        covered.add(str(contract["operation"]))
    return covered


def _recognition(op: Dict[str, Any], observed: Set[str], sites: List[Dict[str, Any]]) -> str:
    """识别行为时多个必要模式也须由同一站点证明。实现兼容性单独判定。"""
    required = set((op.get("applicability") or {}).get("requires_patterns") or [])
    if required:
        kinds = _covered_operations(op)
        proved = any(site["operation"] in kinds and required <= set(site.get("patterns") or []) for site in sites)
        return "matched" if proved else "hint"
    return "matched" if _covered_operations(op) & observed else "hint"


def _uniform_array_signature(signature):
    if not signature or signature["results"] or len(set(signature["params"])) != 1:
        return False
    return bool(re.fullmatch(r"\*\[[1-9][0-9]*\]uint(?:8|16|32|64)", signature["params"][0]))


def _named_word_signature(actual, declared, sites):
    """只按唯一整核站点的逐槽证据比较原始签名和资产 ABI。"""
    if (len(sites) != 1 or "word_view" not in sites[0] or not sites[0].get("whole_shape")
            or sites[0]["whole_shape"] != sites[0].get("operation")):
        return False
    mine, expected = parse_go_signature(actual), parse_go_signature(declared)
    if not mine or not expected:
        return False
    abi = word_abi_types(sites[0].get("word_view"), mine["params"], mine["results"])
    return abi == (expected["params"], expected["results"])


def _named_array_parameters(actual, declared, sites):
    """实现签名给出数组形状，来源站点确认每一个实参指向相同的包内具名数组。"""
    mine, expected = parse_go_signature(actual), parse_go_signature(declared)
    if not mine or mine["results"] or not _uniform_array_signature(expected) or len(sites) != 1:
        return False
    site = sites[0]
    name = site.get("array_name")
    count = len(expected["params"])
    return (isinstance(name, str) and _is_identifier(name) and site.get("array_params") == count
            and mine["params"] == ["*" + name] * count
            and expected["params"][0] == "*" + str(site.get("array_type")))


def _terminal_call_covered(op, fn_info, facts, meta):
    from plan9_calls import abi0_move_effect

    effect = (fn_info.get("observable") or {}).get("terminal_call")
    if (not fn_info.get("has_calls") or not isinstance(effect, dict) or not entry_review(meta or {})
            or op["semantic_contract"]["terminal_call"] != effect.get("operation")):
        return False
    sites = _site_facts(facts, _covered_operations(op))
    if len(sites) != 1 or not _observed(sites[0]):
        return False
    site = sites[0]
    evidence = site["evidence"]
    return (site.get("whole_shape") == op["id"] and site.get("certainty") == "observed"
            and len(evidence) == len(set(evidence)) == fn_info.get("instruction_count")
            and len(evidence) >= 5 and evidence[0] == site.get("anchor")
            and effect == site.get("terminal_call") == abi0_move_effect(evidence[-2]))


def _kernel_applicability(
    op: Dict[str, Any],
    fn_info: Dict[str, Any],
    reasons: List[str],
    facts: List[Dict[str, Any]],
    isa_tags: Set[str],
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """判断完整内核能否替换整个函数。

    依次核对：实现拥有的签名、记忆效果、每个正常出口是否写全结果、写回宽度、是否有数据流事实证明
    算法类别，最后核对资产声明的语义条件。名称、ISA、常量与指令只参与了召回，不能单独放行。
    """
    checks: List[str] = []
    conflicts: List[str] = []
    contract = op.get("semantic_contract") or {}
    declared = (meta or {}).get("go_sig") or op.get("go_sig")
    actual = fn_info.get("go_sig")
    signature = compare_go_signatures(actual, declared)
    # 仅实现明确允许时，接受布局已证实的有符号本机字返回值。入参及其他返回类型仍严格比较。
    if signature["verdict"] == "incompatible" and (meta or {}).get("native_int_result") is True:
        mine, theirs = parse_go_signature(actual), parse_go_signature(declared)
        observed = fn_info.get("observable") or {}
        results = observed.get("results") or []
        if (mine["params"] == theirs["params"] and mine["results"] == ["int"] and theirs["results"] == ["int64"]
                and observed.get("frame_complete") is True and len(results) == 1
                and results[0].get("size") == 8 and results[0].get("type") == "int"):
            signature = {"verdict": "compatible", "differences": []}
            checks.append("native_int_result:64")
    if (signature["verdict"] == "incompatible"
            and _named_word_signature(actual, declared, _site_facts(facts, _covered_operations(op)))):
        signature = {"verdict": "compatible", "differences": []}
        checks.append("word_view")
    if (signature["verdict"] == "incompatible" and (meta or {}).get("same_array_params") is True
            and _named_array_parameters(actual, declared, _site_facts(facts, _covered_operations(op)))):
        signature = {"verdict": "compatible", "differences": []}
        checks.append("same_array_params")
    checks.append(f"signature:{signature['verdict']}")
    conflicts.extend(signature["differences"])
    checks.append("effects")
    observable = fn_info.get("observable") or {}
    expected = contract.get("terminal_call")
    if expected:
        if not _terminal_call_covered(op, fn_info, facts, meta):
            conflicts.append("terminal call requires a whole-function proof and caller review")
        else:
            checks.append("terminal_call:" + expected)
    conflicts.extend(_effects_conflicts(contract, fn_info, covered_call=bool(expected and not conflicts)))
    exits = _exit_findings(observable)
    checks.extend(exits["checks"])
    conflicts.extend(exits["conflicts"])
    if observable.get("results") == [] and str(contract.get("effects") or "") not in ("", "read-only", "no-memory-writes"):
        if not observable.get("state_write_count"):
            conflicts.append("the function returns no result and has no observable state write, but the kernel writes memory")
    spec = op.get("applicability") or {}
    outcome = _evaluate_constraints(spec, fn_info, facts, isa_tags)
    checks.extend(outcome["passed"])
    conflicts.extend(outcome["conflicts"])
    if conflicts:
        return {"applicability": "incompatible", "checks": checks, "conflicts": conflicts, "unchecked": [], "evidence": _evidence_level(reasons)}
    unchecked = list(outcome["unchecked"]) + exits["unchecked"]
    # 指令位宽的整倍数不能证明元素位宽，变址也不能证明连续扫描。
    if not spec.get("requires_facts") and not spec.get("requires_any"):
        unchecked.append("applicability: missing site conditions for whole-function replacement")
        # 实现契约可以指出尚缺的证据。未提供已验证的站点条件时，契约本身不能授权替换。
        scoped = _site_facts(facts, _covered_operations(op))
        if scoped:
            for key in ("element_bits", "access", "bounds", "bound_bits", "result"):
                field = "bound" if key == "bounds" else key
                if key in contract and not all(_value_matches(site.get(field), contract[key]) for site in scoped):
                    unchecked.append(f"fact:{field}")
    if not fn_info.get("mem_pattern") or fn_info["mem_pattern"] == "unknown":
        unchecked.append("effects: memory accesses are unknown")
    if not (meta or {}).get("tiers"):
        unchecked.append("implementation: no kernel tiers available")
    if signature["verdict"] == "unknown":
        unchecked.append("signature: function or asset signature is missing or not a single Go signature")
    if not _covered_operations(op) & {str(fact.get("operation")) for fact in facts}:
        unchecked.append(OPERATION_EVIDENCE)
    if unchecked:
        return {"applicability": "insufficient", "checks": checks, "conflicts": [], "unchecked": unchecked, "evidence": _evidence_level(reasons)}
    if _evidence_level(reasons) == "weak":
        return {"applicability": "insufficient", "checks": checks, "conflicts": [], "unchecked": [SEMANTIC_EVIDENCE], "evidence": "weak"}
    return {"applicability": "full", "checks": checks, "conflicts": [], "unchecked": [], "evidence": _evidence_level(reasons)}


def _structure_applicability(
    op: Dict[str, Any],
    meta: Dict[str, Any],
    fn_info: Dict[str, Any],
    facts: List[Dict[str, Any]],
    isa_tags: Set[str],
) -> Dict[str, Any]:
    """判断骨架能覆盖到什么程度：骨架只提供部分结构，必须对照声明的适用条件，缺失证据时按证据不足处理。"""
    spec = {**(meta.get("applicability") or {}), **(op.get("applicability") or {})}
    remaining = _effects_conflicts(op.get("semantic_contract") or {}, fn_info)
    # operations 只用于召回；没有任何可核对的适用条件就无法证明局部兼容。
    if not any(spec.get(key) for key in CHECKABLE_KEYS):
        return {
            "applicability": "insufficient", "checks": [], "conflicts": [], "evidence": "weak",
            "unchecked": ["applicability: the skeleton declares no checkable constraints, so compatibility is not assumed"],
            "remaining": remaining,
        }
    outcome = _evaluate_constraints(spec, fn_info, facts, isa_tags)
    selected = {}
    if "entry_contracts" in meta:
        scoped = _site_facts(facts, _covered_operations(op))
        site = scoped[0] if len(scoped) == 1 else {}
        if not _observed(site) or len(set(site["evidence"])) != fn_info.get("instruction_count"):
            outcome["unchecked"].append("entry_contracts: one site covering every reachable instruction required")
        else:
            candidates = {name: compare_go_signatures(fn_info.get("go_sig"), contract["go_sig"])
                          for name, contract in _entry_contracts(meta).items()
                          if _value_matches(site.get("width"), contract["width"])}
            matches = [name for name, sig in candidates.items() if sig["verdict"] == "compatible"]
            if len(matches) == 1:
                selected["entry_point"] = matches[0]
                selected["entry_site_id"] = site.get("site_id")
            elif not candidates:
                outcome["conflicts"].append("entry_contracts: no entry for this width")
            else:
                for sig in candidates.values():
                    key = "unchecked" if sig["verdict"] == "unknown" else "conflicts"
                    outcome[key].append(f"entry_contracts: {sig['detail']}")
    if outcome["conflicts"]:
        return {"applicability": "incompatible", "checks": outcome["passed"], "conflicts": outcome["conflicts"], "unchecked": [], "remaining": remaining}
    if outcome["unchecked"]:
        return {"applicability": "insufficient", "checks": outcome["passed"], "conflicts": [], "unchecked": outcome["unchecked"], "remaining": remaining}
    return {**selected, "applicability": "partial", "checks": outcome["passed"], "conflicts": [], "unchecked": [], "remaining": remaining}


def skeleton_site_applicability(
    row: Dict[str, Any],
    site: Dict[str, Any],
    asset: str,
    registry: Dict[str, Any],
) -> Dict[str, Any]:
    """对当前区域实际选中的单个站点复算骨架声明：判定与 match_function 的骨架分支同源。

    函数级结论允许任一站点的 `requires_patterns` 与 `requires_any` 证明适用；这里只把选中站点
    自己的站点事实交给同一判定，甲站点的资格不再替乙站点作证。
    """
    operator = (registry.get("operators") or {}).get(asset) or {}
    meta = ((registry.get("optimizations") or {}).get("skeletons") or {}).get(asset) or {}
    fn_info = fn_info_from_brief_row(row)
    return _structure_applicability(operator, meta, fn_info, [site], set(fn_info.get("isa_tags") or []))


def primitive_applicability(
    header: str, function: str, facts: List[Dict[str, Any]], registry: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """对照操作事实判断单个原语函数的局部适用性。

    原语绑定到一个站点，所以逐站点核对：有站点兼容即为 partial，并给出每个站点的结论与原因。
    """
    manifest = (((registry or load_registry()).get("atoms") or {}).get("primitives") or {}).get(header)
    entry = next((item for item in (manifest or {}).get("functions") or [] if item.get("name") == function), None)
    if entry is None:
        return {"recognition": "hint", "applicability": "incompatible", "conflicts": [f"unknown primitive {header}.{function}"], "unchecked": [], "sites": []}
    declared = {str(operation) for operation in (entry.get("operations") or [])}
    sites = [fact for fact in facts if str(fact.get("operation")) in declared]
    result: Dict[str, Any] = {
        "recognition": "hint",
        "applicability": "insufficient", "conflicts": [], "unchecked": [], "sites": [],
        "operations": sorted(declared & {str(fact.get("operation")) for fact in sites}),
    }
    if not sites:
        result["unchecked"] = ["operation evidence: no extracted operation matches this primitive"]
        return result
    requires = entry.get("requires") or {}
    pattern = (entry.get("analysis_binding") or {}).get("pattern")
    order = {"partial": 0, "insufficient": 1, "incompatible": 2}
    for fact in sites:
        site = {"site_id": fact.get("site_id"), "operation": fact.get("operation"), "conflicts": [], "unchecked": []}
        if not _observed(fact):
            site["unchecked"].append("operation evidence: missing or uncertain instruction references")
        elif all(k in requires and _value_matches(fact.get(k), requires[k]) for k in entry.get("recognition_fields") or []):
            result["recognition"] = "matched"
        if not requires and not pattern:
            site["unchecked"].append("applicability: missing primitive site conditions")
        if pattern and pattern not in (fact.get("patterns") or []):
            site["unchecked"].append(f"pattern:{pattern}")
        for key, expected in (requires if isinstance(requires, dict) else {}).items():
            if not _known(fact.get(key)):
                site["unchecked"].append(f"{key}: not extracted")
            elif not _value_matches(fact[key], expected):
                site["conflicts"].append(f"{key}: {_show(fact[key])} vs primitive requirement {_show(expected)}")
        # 可读余量与别名关系需要布局探测或计划补证，原语自己无法从指令得出。
        site["unchecked"].extend(["readable-margin", "aliasing"])
        if site["conflicts"]:
            site["applicability"] = "incompatible"
        elif [item for item in site["unchecked"] if item not in ("readable-margin", "aliasing")]:
            site["applicability"] = "insufficient"
        else:
            site["applicability"] = "partial"
        result["sites"].append(site)
    result["sites"].sort(key=lambda site: (order[site["applicability"]], str(site["site_id"])))
    best = result["sites"][0]
    result["applicability"] = best["applicability"]
    if best["applicability"] == "partial":
        result["unchecked"] = list(best["unchecked"])
    else:
        result["conflicts"] = list(dict.fromkeys(item for site in result["sites"] for item in site["conflicts"]))
        result["unchecked"] = list(dict.fromkeys(item for site in result["sites"] for item in site["unchecked"]))
    return result


def _recall_primitives(
    registry: Dict[str, Any],
    isa_tags: Set[str],
    opcodes: Set[str],
    facts: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """按操作事实与可替代的 x86 指令召回原语函数；只有操作事实能证明局部适用，指令提示只作线索。"""
    recalled: List[Dict[str, Any]] = []
    operations = {str(fact.get("operation")) for fact in facts}
    # 一次汇总源指令。替换提示属于头文件，不能为每个函数重复求交集。
    observed = {str(x).upper() for group in (isa_tags, opcodes) for x in group}
    for header, manifest in sorted(((registry.get("atoms") or {}).get("primitives") or {}).items()):
        replaced = {str(x).upper() for x in (manifest.get("replaces_x86") or [])}
        hints = sorted(replaced & observed)
        for entry in manifest.get("functions") or []:
            declared = {str(o) for o in (entry.get("operations") or [])}
            hits = sorted(declared & operations)
            if not hits and not hints:
                continue
            item: Dict[str, Any] = {
                "id": f"{header}.{entry.get('name')}",
                "kind": "primitive",
                "header": f"atoms/primitives/{manifest.get('header')}",
                "signature": entry.get("signature"),
                "tier": entry.get("tier"),
                "recall": [f"operation:{hit}" for hit in hits] + [f"atom:{hint.lower()}" for hint in hints],
                "recognition": "hint",
                "applicability": "insufficient",
                "conflicts": [],
                "unchecked": ["operation evidence: only the replaced x86 instruction matched"],
                "sites": [],
            }
            if hits:
                verdict = primitive_applicability(header, str(entry.get("name")), facts, registry)
                item.update(
                    recognition=verdict["recognition"],
                    applicability=verdict["applicability"], conflicts=verdict["conflicts"], unchecked=verdict["unchecked"],
                    sites=verdict["sites"],
                )
            recalled.append(item)
    recalled.sort(key=lambda item: (item["applicability"] != "partial", item["id"]))
    return recalled


def _shared_causes(fact, shared):
    """挂起的共享值在切片之外由谁使用、是否沿回边携带。旧摘要没有消费者记录时只保留值。"""
    rows = fact.get("outputs")
    if not isinstance(rows, dict) or any(
            not isinstance(rows.get(value), dict) or not isinstance(rows[value].get("consumers"), dict)
            for value in shared):
        return {}
    return {"consumers": {value: rows[value]["consumers"] for value in shared},
            "carried": sorted(value for value in shared if rows[value].get("carried"))}


def _vector_check(fact, ids, writes, live, width):
    """核对站点内向量写入的位段证明：返回 "pass"、"invalid"，或挂起记录的附加字段。

    站点写了向量单元就必须带证明，每个被写单元记录确定写入的位宽、三个位段的状态，以及仍被
    观察的位段和读者。旧摘要没有证明时不放行。读到比写入更宽的直接消费者和调用方观察必须出现
    在同一单元的被观察列表里；删去观察、消费者或整段证明都按无效证据处理。
    """
    values = [value for value in writes if _VECTOR_UNIT.fullmatch(value.rpartition(":")[2])]
    if not values:
        return "pass" if "vector" not in fact else "invalid"
    if fact.get("vector") is None:
        return {"reason": "vector-unproven", "values": values}
    from plan9_isa import VECTOR_SEGMENTS
    proof, rows = fact["vector"], fact.get("outputs") or {}
    remaining = set(values)
    if (not isinstance(proof, list) or not proof or not isinstance(rows, dict) or set(rows) != set(live)
            or any(not isinstance(row, dict) or not isinstance(row.get("consumers"), dict)
                   or type(row.get("carried")) is not bool
                   or any(not _known(c) or bits is not None and (type(bits) is not int or bits <= 0)
                          for c, bits in row["consumers"].items())
                   for row in rows.values())):
        return "invalid"
    pending = []
    for row in proof:
        if (not isinstance(row, dict)
                or set(row) != {"operation", "unit", "write_bits", "segments", "reads", "observed", "unobserved"}
                or row["operation"] not in ids
                or not isinstance(row["unit"], str) or not _VECTOR_UNIT.fullmatch(row["unit"])
                or row["operation"] + ":" + row["unit"] not in remaining
                or type(row["write_bits"]) is not int or row["write_bits"] <= 0
                or width is not None and row["write_bits"] > width
                or not isinstance(row["segments"], list) or len(row["segments"]) != len(VECTOR_SEGMENTS)
                or any(state not in _VECTOR_STATES for state in row["segments"])
                or not isinstance(row["reads"], dict)
                or any(not isinstance(u, str) or not _VECTOR_UNIT.fullmatch(u) or type(bits) is not int or bits <= 0
                       for u, bits in row["reads"].items())
                or not isinstance(row["observed"], list)):
            return "invalid"
        remaining.remove(row["operation"] + ":" + row["unit"])
        # 每个未写满的位段必须明确说明仍被观察或已证明无观察者。
        # 缺记录无法证明死值，间接读取也可能跨越一次保留高位的窄写。
        states = row["segments"]
        if (row["write_bits"] not in VECTOR_SEGMENTS
                or any((state == "written") != (top <= row["write_bits"])
                       for state, top in zip(states, VECTOR_SEGMENTS) if state != "unknown")):
            return "invalid"
        seen = set()
        for item in row["observed"]:
            if (not isinstance(item, dict) or set(item) != {"segment", "bits", "consumers"}
                    or type(item["segment"]) is not int or not 0 <= item["segment"] < len(row["segments"])
                    or row["segments"][item["segment"]] not in _VECTOR_REASONS or item["segment"] in seen
                    or not isinstance(item["bits"], list) or len(item["bits"]) != 2
                    or any(type(bits) is not int for bits in item["bits"])
                    or item["bits"] != [((0,) + VECTOR_SEGMENTS)[item["segment"]], VECTOR_SEGMENTS[item["segment"]]]
                    or not item["consumers"]
                    or not isinstance(item["consumers"], dict)
                    or any(not _known(c) or type(bits) is not int or bits <= 0
                           for c, bits in item["consumers"].items())):
                return "invalid"
            seen.add(item["segment"])
            pending.append(dict(item, operation=row["operation"], unit=row["unit"],
                                state=row["segments"][item["segment"]]))
        dead = [i for i, state in enumerate(states) if state != "written" and i not in seen]
        if row["unobserved"] != dead or any(states[i] == "unknown" for i in dead):
            return "invalid"
        readers = {c for item in row["observed"] for c in item["consumers"]}
        consumers = rows.get(row["operation"] + ":" + row["unit"], {}).get("consumers", {})
        for consumer, bits in consumers.items():
            by_caller = consumer == OBSERVED_BY_CALLER
            if by_caller and not seen or not by_caller and (bits or 0) > row["write_bits"] and consumer not in readers:
                return "invalid"
    if remaining:
        return "invalid"
    if not pending:
        return "pass"
    reason = _VECTOR_REASONS[pending[0]["state"]]
    for item in pending:
        del item["state"]
    return {"reason": reason, "values": sorted({f"{item['operation']}:{item['unit']}" for item in pending}),
            "observed": pending}


def _binding_for_site(site, fid, fact, spec, width=None):
    """模式、指令、值绑定和切片外使用都须来自同一个站点。旧摘要缺项时仅保留候选。"""
    ids = fact.get("operations")
    values = fact.get("bindings")
    live, writes = fact.get("live_out"), fact.get("writes")
    if (fact.get("kind") != spec["pattern"] or not isinstance(ids, list) or not ids
            or not isinstance(values, dict) or not isinstance(live, list) or not isinstance(writes, list)
            or not all(isinstance(v, str) and _known(v) for v in (*ids, *live, *writes))
            or ids[0] != site.get("anchor") or not set(ids) <= set(site["evidence"])
            or not set(live) <= set(writes) or not {v.partition(":")[0] for v in writes} <= set(ids)):
        return None
    result = spec["result"]
    names = [result] if isinstance(result, str) else result
    outputs = {name: values.get(name) for name in names}
    params = {k: values.get(k) for k in spec["parameters"]}
    if site["site_id"] == fid and (site["evidence"] != ids or any(
            k not in site or type(site[k]) is not type(v) or site[k] != v for k, v in values.items())):
        return None
    # 区域引用的模式没有同名站点可直接比对。数值须与区域一致，值引用必须来自实际读取。
    if site["site_id"] != fid and any(
            (type(value) is not int if key in spec.get("site_parameters", {}) else not isinstance(value, str))
            for key, value in params.items()):
        return None
    if (not outputs or any(not isinstance(v, str) or v not in writes for v in outputs.values())
            or len(set(outputs.values())) != len(names)
            or any(type(v) not in (str, int) or not _known(v) for v in params.values())
            or any(not _value_matches(site.get(field), params[key])
                   for key, field in spec.get("site_parameters", {}).items())):
        return None
    binding = {"site_id": site["site_id"], "fact": fid, "operations": ids}
    # 参数引用被替换指令自身的加载值时，必须由契约明确保留原位置、原宽度的读。
    loads = fact.get("loads", {})
    inputs = fact.get("inputs")
    if not isinstance(inputs, list) or not all(isinstance(v, str) and _known(v) for v in inputs):
        return None
    required = {}
    for key, value in params.items():
        if isinstance(value, str) and value.partition(":")[0] in ids:
            bits = spec.get("input_load_bits", {}).get(key)
            if (not value.endswith(":memory") or type(bits) is not int or not isinstance(loads, dict)
                    or type(loads.get(value)) is not int or loads[value] != bits):
                return dict(binding, reason="unavailable-input", values=[value])
            required[key] = {"value": value, "width_bits": bits, "operation": value.partition(":")[0]}
        elif isinstance(value, str) and value not in inputs:
            return None
    if loads != {load["value"]: load["width_bits"] for load in required.values()}:
        return None
    if required:
        binding["required_loads"] = required
    shared = sorted(set(live) - set(outputs.values()))
    if shared:
        return dict(binding, reason="shared-output", values=shared, **_shared_causes(fact, shared))
    vector = _vector_check(fact, ids, writes, live, width)
    if vector == "invalid":
        return None
    if vector != "pass":
        return dict(binding, **vector)
    if isinstance(result, str):
        return dict(binding, parameters=params, result=outputs[result])
    return dict(binding, parameters=params, results=outputs,
                live_results=[name for name, value in outputs.items() if value in live])


def resolve_bindings(primitives, facts, evidence, registry):
    """同一计算供多处查表使用时只计一次。不同替换共享指令时整组保留，避免切断数据流。

    提示不参与受管绑定的裁决。同一操作最多提示一次，未选的重叠窗口保留完整证据。
    """
    sites = {}
    for fact in facts:
        sid = fact.get("site_id")
        if sid:
            sites[sid] = fact if sid not in sites else None
    claims, advised, owners = {}, {}, defaultdict(list)
    for item in primitives:
        item["bindings"], item["advisory_sites"] = [], []
        entry = primitive_entry(registry, item["id"])
        spec = (entry or {}).get("analysis_binding")
        if not spec or item["applicability"] != "partial":
            continue
        advisory = binding_role(entry) == ADVISORY_INLINE
        # 契约声明的结果位宽：站点内向量写入不得比它宽，实际 256 位计算不能落到 128 位原语。
        width = (entry.get("requires") or {}).get("width")
        for verdict in item["sites"]:
            site = sites.get(verdict["site_id"])
            if not site or verdict["applicability"] != "partial":
                continue
            for fid in dict.fromkeys(site.get("pattern_ids") or ()):
                binding = _binding_for_site(site, fid, evidence.get(fid, {}), spec, width if type(width) is int else None)
                if not binding:
                    continue
                if "reason" in binding:
                    item.setdefault("pending_bindings", []).append(binding)
                    continue
                key = item["id"], fid
                group = advised if advisory else claims
                if key in group:
                    previous = group[key][1]
                    previous.setdefault("site_ids", [previous["site_id"]]).append(site["site_id"])
                    continue
                group[key] = item, binding
                if not advisory:
                    for oid in binding["operations"]:
                        owners[oid].append(item["id"])
    # 沿用候选和站点的顺序，保留完整窗口，不将共享的中间操作拆给两个提示。
    hinted = set()
    for item, binding in advised.values():
        if hinted.isdisjoint(binding["operations"]):
            item["advisory_sites"].append(binding)
            hinted.update(binding["operations"])
        else:
            item.setdefault("pending_bindings", []).append(dict(binding, reason="overlap"))
    conflicts = {oid: keys for oid, keys in owners.items() if len(keys) > 1}
    for item, binding in claims.values():
        if any(oid in conflicts for oid in binding["operations"]):
            item.setdefault("pending_bindings", []).append(dict(binding, reason="overlap"))
        else:
            item["bindings"].append(binding)
    return conflicts


def _select_migration_route(
    kernels: List[Dict[str, Any]],
    skeletons: List[Dict[str, Any]],
    short_scalar: bool,
    insn_count: int,
    fn_info: Dict[str, Any],
    primitives: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[str, str]:
    """根据适用性判断与上下文证据确定实施路线及可读原因。

    没有可直用的整核时，先说明可以绑定哪些原语与区域、还缺什么；Go 参考只解释剩余行为，
    不能用“翻译完整 Go 参考”盖过已选资产。编写 C 时用哪个参考由 `_select_c_seed_route` 独立给出，
    这里不再返回 `go-pure-fallback`。
    """
    ucs = fn_info.get("upstream_c_source") or {}
    fallback = fn_info.get("pure_go_fallback")
    full = [item for item in kernels if item["applicability"] == "full"]
    if full:
        return "standard-kernel", (
            f"Kernel {full[0]['id']} matches the signature, effects, every exit and its declared semantic conditions; "
            "compile via c2plan9.py"
        )
    if ucs.get("file") and ucs.get("confidence") in ("high", "medium"):
        return "upstream-c", f"Found upstream C source `{ucs['file']}` ({ucs.get('kind', 'portable-c')}); adapt for c2plan9.py"
    for item in skeletons:
        if item.get("entry_point") and item["applicability"] == "partial":
            return "c2plan9-skeleton", (
                f"Check the preconditions for {item['id']} and call {item['entry_point']} with the original parameters."
            )
    if short_scalar:
        return "short-scalar-plan9", f"Short scalar leaf ({insn_count} insns); compile scalar C through a verified c2plan9 batch"
    bindable = [item["id"] for item in primitives or [] if item.get("bindings")]
    if bindable:
        return "c2plan9-primitive", (
            f"Use {bindable} only for the operations listed in their bindings. Preserve all remaining operations. "
            + (f"the Go reference `{fallback.get('file', '')}` only explains the remaining behavior" if fallback else "no Go reference is available for the remaining behavior")
        )
    usable = [item for item in skeletons if item["applicability"] in ("partial", "full")]
    if usable:
        return "c2plan9-skeleton", (
            f"Check the region and parameters for skeleton `{usable[0]['id']}` before binding it in the plan."
        )
    return "c2plan9-isa-synthesize", "Synthesize freestanding C from data-flow regions and atoms/primitives/, then compile via c2plan9.py"


def _select_c_seed_route(
    fn_info: Dict[str, Any],
    kernels: List[Dict[str, Any]],
) -> Tuple[str, str]:
    """独立选择编写 C 时可用的算法参考，与实施路线分开。

    优先用已选的完整实现或有来源证据的上游 C，其次是与入口声明核对过的同入口 Go 基线。
    `go-pure-fallback` 保持原义：把 Go 参考译成 freestanding C 再编译，Go 代码只是阅读材料和差分对照，
    交付物仍是 ARM64 汇编。续写、互补分支、调用方基线与其他构建下的实现只供阅读，不能凭它们选出整函数基线。
    """
    full = [item["id"] for item in kernels if item["applicability"] == "full"]
    if full:
        return "standard-kernel", (
            f"The selected kernel `{full[0]}` is the whole-function implementation; start from its C source and tiers in "
            "standard_kernel_sources"
        )
    ucs = fn_info.get("upstream_c_source") or {}
    if ucs.get("file") and ucs.get("confidence") in ("high", "medium"):
        return "upstream-c", f"Upstream C `{ucs['file']}` ({ucs.get('kind', 'portable-c')}) has source evidence; adapt it for c2plan9.py"
    fallback = fn_info.get("pure_go_fallback") or {}
    status = fn_info.get("fallback_status") or {}
    lines = fallback.get("lines") or ["", ""]
    if fallback and status.get("verdict") == "located":
        return "go-pure-fallback", (
            f"Translate Go reference `{fallback.get('file', '')}:{lines[0]}-{lines[1]}` to freestanding C using atoms "
            "and compile via c2plan9.py ("
            + ("source checked" if status.get("source_checked") else "graph evidence only, source not rechecked")
            + "); reading material and test oracle, not the ARM64 deliverable"
        )
    notes = [C_SEED_NONE]
    if fallback:
        # 旧摘要只存了 pure_go_fallback 而没有基线资格记录，它可能来自续写或互补分支：只留作线索，要求重新提取。
        notes.append(
            f"the stored pure_go_fallback `{fallback.get('file', '')}:{fallback.get('func', '')}` has no baseline "
            "qualification, keep it as a reading clue and re-extract"
        )
    roles = sorted({role for reference in fn_info.get("go_references") or [] for role in reference.get("roles") or []})
    if roles:
        notes.append(f"reading aids only: {', '.join(roles)}")
    return "c2plan9-isa-synthesize", "; ".join(notes)


# 召回原因里只说明出现了某种 x86 指令、ISA 标签或 SIMD 信号的四类；只有这些原因的候选是弱提示。
GENERIC_RECALL = frozenset({"isa", "opcode", "signal", "atom"})
C_SEED_NONE = (
    "No algorithm reference (no full kernel, no sourced upstream C, no located entry baseline): implement from the "
    "behavior evidence"
)


def _recall_kinds(candidate: Dict[str, Any]) -> Set[str]:
    return {str(reason).split(":", 1)[0] for reason in candidate.get("recall") or []}


def _generic_recall(candidate: Dict[str, Any]) -> bool:
    """候选是否只凭通用信号召回：召回原因只有 ISA 标签、指令、SIMD 信号或被替换的 x86 指令。"""
    return not _recall_kinds(candidate) - GENERIC_RECALL


def weak_hint(candidate: Dict[str, Any]) -> bool:
    """弱提示：只凭通用信号召回，且既不可执行也没有证明局部条件。摘要默认列表不展示，JSON 照常保留。"""
    return _generic_recall(candidate) and candidate.get("applicability") not in ("full", "partial")


def weak_hint_kind(candidate: Dict[str, Any]) -> Optional[str]:
    """弱提示的召回依据：`replaced-x86-instruction` 只凭被替换的 x86 指令，`generic-signal` 只凭 ISA 标签、指令或 SIMD 信号。"""
    if not weak_hint(candidate):
        return None
    return "replaced-x86-instruction" if not _recall_kinds(candidate) - {"atom"} else "generic-signal"


def _site_summary(item: Dict[str, Any], key: str) -> Optional[Dict[str, Any]]:
    """把一个原语候选在 `key`（`pending_bindings` 或 `advisory_sites`）里的站点记录汇总成一条摘要。"""
    records = item.get(key) or []
    if not records:
        return None
    summary: Dict[str, Any] = {"id": item["id"], "sites": 0, "operations": 0, "site_ids": []}
    for record in records:
        ids = record.get("site_ids") or [record["site_id"]]
        summary["sites"] += len(ids)
        summary["operations"] += len(record["operations"])
        summary["site_ids"].extend(sid for sid in ids if sid not in summary["site_ids"])
    summary["site_ids"] = summary["site_ids"][:4]
    if key == "pending_bindings":
        summary["reasons"] = sorted({str(record.get("reason")) for record in records})
        summary["values"] = sorted({str(value) for record in records for value in record.get("values") or []})[:4]
    return summary


def _local_sites(primitives: List[Dict[str, Any]], key: str) -> List[Dict[str, Any]]:
    """函数级的挂起绑定或可选站点摘要，按资产 ID 排序；逐站点的完整记录仍在各候选的同一字段里。"""
    summaries = (_site_summary(item, key) for item in primitives)
    return sorted((summary for summary in summaries if summary), key=lambda summary: summary["id"])


# 同族变体归组：剥离纯 x86 档位后缀得到族名；安全与位宽语义后缀不同的变体不合并。
TIER_SUFFIX_RE = re.compile(r"(?:_?(?:avx512\w*|avx2|avx|bmi2|bmi|sse\d*|amd64|archv\d+|v\d+))+$", re.I)
SEMANTIC_MODE_SUFFIX_RE = re.compile(r"(?:_?(?:safe|unsafe|exact|overrun|slack|lte56|56bits|56))$", re.I)


def annotate_variant_families(briefs: List[Dict[str, Any]], isa_tags: Optional[List[List[str]]] = None) -> None:
    """将同文件内多档位 x86 变体归组并标注主变体/冗余变体，同时保护独立安全边界语义变体。

    `isa_tags` 按下标给出每个变体的 ISA 标签，供没有 `fingerprints` 的重放结果使用；缺省读行内的指纹。
    """
    tags_of = {
        id(item): set(isa_tags[index] if isa_tags is not None else (item.get("fingerprints") or {}).get("isa_tags") or [])
        for index, item in enumerate(briefs)
    }
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for b in briefs:
        raw_sym = b.get("symbol", "").lstrip("·")
        if b.get("migration_route") in REVIEW_ROUTES:
            # 档位后缀不能证明平台操作或尚未还原的路径等价。
            b.update(variant_family=raw_sym, variant_role="primary", skip_reason="")
            continue
        fam = TIER_SUFFIX_RE.sub("", raw_sym) or raw_sym
        key = f"{b.get('file', '')}::{fam}"
        b["variant_family"] = fam
        groups.setdefault(key, []).append(b)

    def _semantic_tag(sym_name: str) -> str:
        """提取符号名中的安全边界/位宽语义后缀（如 safe/unsafe/exact/overrun）。"""
        base = TIER_SUFFIX_RE.sub("", sym_name.lstrip("·"))
        m = SEMANTIC_MODE_SUFFIX_RE.search(base)
        return m.group(0).lstrip("_").lower() if m else ""

    def tier_rank(item: Dict[str, Any]) -> Tuple[int, int, int, int, str]:
        """计算同族变体排序键：优先选择无语义特化且基础档位的符号作为 primary。"""
        sym = item.get("symbol", "").lower()
        tags = tags_of[id(item)]
        is_sem = 1 if _semantic_tag(sym) else 0
        is_bmi2 = 1 if ("bmi2" in sym or "bmi" in sym) else 0
        is_avx512 = 1 if ("avx512" in sym or "AVX512" in tags) else 0
        is_amd64 = 0 if "amd64" in sym else 1
        return (is_sem, is_bmi2, is_avx512, is_amd64, sym)

    for _, members in groups.items():
        if len(members) <= 1:
            sym = members[0].get("symbol", "")
            if _semantic_tag(sym):
                members[0]["variant_role"] = "distinct-semantic-mode"
                members[0]["keep_separate_reason"] = (
                    "Distinct memory-slack or bit-budget semantics; MUST keep separate arm64 kernel and dispatch (do NOT merge safe/unsafe)"
                )
            else:
                members[0]["variant_role"] = "primary"
            members[0]["skip_reason"] = ""
            continue
        ranked = sorted(members, key=tier_rank)
        primary = ranked[0]
        primary_sym = primary.get("symbol", "").lstrip("·")
        primary["variant_role"] = "primary"
        primary["skip_reason"] = ""
        for dup in ranked[1:]:
            sym_l = dup.get("symbol", "").lower()
            if _semantic_tag(sym_l) != _semantic_tag(primary_sym):
                dup["variant_role"] = "distinct-semantic-mode"
                dup["skip_reason"] = ""
                dup["keep_separate_reason"] = (
                    f"Distinct memory-slack/bit-budget semantic mode from `{primary_sym}`; "
                    "MUST preserve separate overrun-fast vs bounds-exact arm64 kernel and Go dispatch"
                )
            elif "bmi2" in sym_l or "bmi" in sym_l or "avx512" in sym_l:
                dup["variant_role"] = "redundant-x86-tier"
                dup["skip_reason"] = f"Redundant x86 ISA tier of `{primary_sym}`; ARM64 merges into primary dispatch"
            else:
                dup["variant_role"] = "sibling-variant"
                dup["skip_reason"] = ""


def finalize_variant_routes(briefs: List[Dict[str, Any]]) -> None:
    """将归组后判定的 `redundant-x86-tier` 变体路线覆写为跳过，避免重复实现。"""
    for b in briefs:
        if b.get("variant_role") == "redundant-x86-tier":
            reason = b.get("skip_reason") or "Redundant x86 ISA tier; merged into primary ARM64 dispatch"
            b["migration_route"] = "skip-redundant-x86-tier"
            b["migration_reason"] = reason
            b["c_seed_route"] = "skip-redundant-x86-tier"
            b["c_seed_reason"] = reason


def replay_variant_routes(document: Any, results: List[Dict[str, Any]], isa_tags: List[List[str]]) -> None:
    """`match --brief-json` 的变体收尾，与摘要生成共用同一规则。

    完整文档（`briefs` 的行数等于 `function_count`，每行带符号和文件）按现有分组依据重算角色再收尾路线。
    单行或缺成员时不重算；输入里已有的角色和路线一律不带出，所以不会新增跳过结论。
    """
    rows = document.get("briefs") if isinstance(document, dict) else None
    complete = (
        isinstance(rows, list) and document.get("function_count") == len(rows) == len(results)
        and all(row.get("symbol") is not None and row.get("file") for row in results)
    )
    if complete:
        annotate_variant_families(results, isa_tags)
    finalize_variant_routes(results)


def fn_info_from_brief_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """由一行函数摘要构造匹配输入。

    brief.py 生成摘要与 `asset_registry.py match --brief-json` 复算共用这一映射，
    所以从摘要复算得到的候选、适用性与结论和摘要本身一致。
    """
    fp = row.get("fingerprints") or {}
    host = row.get("go_host") or {}
    pattern = fp.get("memory_pattern") or ""
    opaque = fp.get("has_opaque_control_flow")
    if opaque is None:
        # 旧摘要只保存六条缺口，未还原的可达数据指令也说明路径可能已被截断。
        visible = (row.get("gaps") or {}).get("items") or []
        opaque = (any(gap.get("reason") == "opaque-control-flow" for gap in visible)
                  or bool({"BYTE", "WORD", "LONG", "QUAD", "DWORD"}.intersection(fp.get("opcodes") or [])))
    return {
        "function_id": row.get("function_id"),
        "symbol": row.get("symbol", ""),
        "go_name": host.get("name") or row.get("symbol", ""),
        "pkg_name": host.get("package", ""),
        "go_sig": host.get("signature", ""),
        "isa_tags": fp.get("isa_tags") or [],
        "amd64_signals": fp.get("amd64_idioms") or [],
        "magic_constants": fp.get("magic_constants") or [],
        "opcodes": fp.get("opcodes") or [],
        "natural_loop_count": fp.get("natural_loop_count") or 0,
        "instruction_count": fp.get("instruction_count") or 0,
        "has_indirect_jump": fp.get("has_indirect_jump") or False,
        "external_jump_targets": fp.get("external_jump_targets") or [],
        "has_opaque_control_flow": opaque,
        "returns_symbol_address": any(item.get("symbol_address")
                                      for item in (row.get("sinks") or {}).get("abi_returns") or []),
        "has_calls": fp.get("has_calls") or False,
        "has_early_exit": fp.get("has_early_exit") or False,
        "mem_pattern": pattern,
        "memory_widths": fp.get("memory_widths") or [],
        "indexed_memory": fp.get("indexed_memory") is True or "indexed" in pattern,
        "gc_pointer_writes": row.get("gc_pointer_writes") or [],
        "upstream_c_source": row.get("upstream_c_source"),
        "pure_go_fallback": row.get("pure_go_fallback"),
        # 参考来源的选择依据：入口基线的资格记录、按角色分层的参考与其他构建下的同名实现。旧摘要没有这些键时按空处理。
        "fallback_status": row.get("fallback_status") or {},
        "go_references": row.get("go_references") or [],
        "other_build_implementations": row.get("other_build_implementations") or [],
        "facts": [*(row.get("operations") or []), *(row.get("pattern_sites") or [])],
        "pattern_kinds": row.get("pattern_kinds") or [],
        "binding_facts": row.get("binding_facts") or {},
        "observable": row.get("observable") or {},
        "regions": [
            {"region_id": region.get("region_id"), "operations": region.get("operations") or [],
             "state_writes": region.get("state_writes") or 0, "abi_returns": region.get("abi_returns") or 0}
            for region in row.get("regions") or []
        ],
    }


def _platform_review(opcodes: Set[str]) -> str:
    """只标注须复核的外部观测，不能据指令名判定用途或豁免。"""
    counters = sorted(opcodes & COUNTER_READS)
    queries = sorted(opcodes.intersection(CPU_QUERIES))
    if counters:
        return (f"Counter read {', '.join(counters)}: verify ordering, units, frequency and consumers. "
                "A serialized counter read is not a capability test.")
    if queries:
        return (f"Platform query {', '.join(queries)}: inspect the return contract, exported values and all "
                "consumers on both builds. Prove dispatch to each delivered computation.")
    return ""


def match_function(fn_info: Dict[str, Any], registry: Dict[str, Any]) -> Dict[str, Any]:
    """将解析出的 amd64 Plan 9 函数特征字典与三库资产匹配：先召回，再逐项判断适用性。

    名称、ISA、指令与常量只用于召回；完整内核只有在实现拥有的签名与记忆效果核对通过、
    每个正常出口写全结果、并且数据流事实证明了算法类别之后，才允许直接编译。
    """
    go_name = str(fn_info.get("go_name") or fn_info.get("symbol") or "").lstrip("·")
    pkg_name = str(fn_info.get("pkg_name") or "")
    name_l = f"{pkg_name}.{go_name}".lower()
    parts = split_identifier(go_name)
    fn_words = _Words(parts)
    name_words = _Words(split_identifier(re.sub(r"[^A-Za-z0-9]+", " ", pkg_name)) + parts) if pkg_name else fn_words
    isa_tags: Set[str] = set(fn_info.get("isa_tags") or [])
    amd64_signals: Set[str] = set(fn_info.get("amd64_signals") or [])
    magic_list = fn_info.get("magic_constants") or []
    magic_names: Set[str] = {str(m.get("meaning") or "") for m in magic_list if isinstance(m, dict) and m.get("meaning")}
    opcodes: Set[str] = {str(op).upper() for op in (fn_info.get("opcodes") or [])}
    review = _platform_review(opcodes)
    review_route = PLATFORM_REVIEW
    if not review and fn_info.get("returns_symbol_address"):
        review_route = ADDRESS_REVIEW
        review = "A result stores a symbol address. Verify linkage, offset, target ABI and consumers."
    external_targets = fn_info.get("external_jump_targets") or []
    if external_targets:
        review_route = CONTROL_FLOW_REVIEW
        review = ("External jump " + ", ".join(f"`{t}`" for t in external_targets[:4])
                  + " leaves this function. Verify the target, ABI, results and side effects. "
                  "Do not replace the jump with an empty RET. " + review).strip()
    if fn_info.get("has_opaque_control_flow"):
        review_route = CONTROL_FLOW_REVIEW
        review = ("Unresolved control flow. Check the source disassembly, successors and observable writes. "
                  + review).rstrip()
    loop_count = int(fn_info.get("natural_loop_count") or 0)
    insn_count = int(fn_info.get("instruction_count") or 0)
    has_indirect_jump = bool(fn_info.get("has_indirect_jump"))
    has_simd = any(t in ("SSE", "AVX2", "AVX512") for t in isa_tags)
    facts = [fact for fact in (fn_info.get("facts") or []) if isinstance(fact, dict) and fact.get("operation")]

    opts = registry.get("optimizations") or {}
    kernels = opts.get("kernels") or {}
    playbooks = opts.get("playbooks") or {}
    operators = registry.get("operators") or {}

    kernel_hits, skeleton_hits, contract_hits = _recall_operators(
        operators, name_words, name_l, fn_words, isa_tags, amd64_signals, magic_names, opcodes,
        has_simd, loop_count, facts, set(fn_info.get("pattern_kinds") or []),
    )
    pb_hits = _eval_playbooks(
        playbooks, name_words, name_l, fn_words, isa_tags, amd64_signals, magic_names, opcodes, has_simd, loop_count
    )
    primitives = _recall_primitives(registry, isa_tags, opcodes, facts)

    matched_standard_kernel: Optional[str] = None
    std_sources: Optional[Dict[str, Any]] = None
    selected_kernel: Optional[Dict[str, Any]] = None
    best_kernel_op: Optional[Dict[str, Any]] = None
    kernel_items: List[Dict[str, Any]] = []
    for score, oid, op, reasons in kernel_hits:
        verdict = _kernel_applicability(op, fn_info, reasons, facts, isa_tags, kernels.get(oid) or {})
        if review and verdict["applicability"] == "full":
            verdict["applicability"] = "insufficient"
            verdict["unchecked"].append(review)
        kernel_items.append({"id": oid, "kind": "kernel", "score": score, "recall": reasons, **verdict})
    full = [item for item in kernel_items if item["applicability"] == "full"]
    if kernel_items:
        _, matched_kernel_id, best_kernel_op, _ = kernel_hits[0]
        kmeta = kernels.get(matched_kernel_id) or {}
        best_kernel_op = {**best_kernel_op, "_kernel_meta": kmeta}
    if full:
        # ID、源码、档位与所需特性都从同一个被判可直用的内核派生，不用排在前面的另一个候选的路径。
        chosen = full[0]
        # 已证实整核的手册由算子直接给出，不依赖函数名称召回。
        playbook = (operators.get(chosen["id"]) or {}).get("playbook_ref")
        if playbook:
            for pid, meta in playbooks.items():
                if meta.get("_path") == playbook and pid not in pb_hits:
                    pb_hits.append(pid)
        kmeta = kernels.get(chosen["id"]) or {}
        kdir = kmeta.get("_dir") or f"optimizations/kernels/{chosen['id']}"
        std_sources = {
            tname: {
                "src": f"{kdir}/{tinfo['src']}",
                "march": tinfo["march"],
                "no_vectorize": bool(tinfo.get("no_vectorize", False)),
                **({"slice_mode": tinfo["slice_mode"]} if "slice_mode" in tinfo else {}),
                "requires": list(tinfo.get("requires") or []),
            }
            for tname, tinfo in (kmeta.get("tiers") or {}).items()
        }
        selected_kernel = {
            "id": chosen["id"],
            "go_sig": kmeta.get("go_sig") or (operators.get(chosen["id"]) or {}).get("go_sig"),
            "tiers": std_sources,
        }
        matched_standard_kernel = chosen["id"]
    fast_path = bool(full)

    skeleton_items: List[Dict[str, Any]] = []
    for score, oid, op, reasons in skeleton_hits:
        verdict = _structure_applicability(op, opts.get("skeletons", {}).get(oid) or {}, fn_info, facts, isa_tags)
        skeleton_items.append({"id": oid, "kind": "skeleton", "score": score, "recall": reasons, **verdict})
    contract_items = [
        {"id": oid, "kind": "contract", "score": score, "recall": reasons, "applicability": "contract-only",
         "checks": [], "conflicts": [], "unchecked": ["implementation: the operator has no asset yet"]}
        for score, oid, op, reasons in contract_hits
    ]
    sites = [fact for fact in facts if _observed(fact)]
    observed = {fact["operation"] for fact in sites}
    for item in kernel_items + skeleton_items + contract_items:
        item["recognition"] = _recognition(operators[item["id"]], observed, sites)
    order = {"full": 0, "partial": 1, "insufficient": 2, "incompatible": 3, "contract-only": 4}
    skeleton_items.sort(key=lambda item: (order[item["applicability"]], -item["score"], item["id"]))
    # 被判不兼容的候选不作为匹配结果：先看内核，再看骨架，同类里按适用性排序。
    # 只凭通用信号召回的骨架和内核不作为匹配结果：它们还没有证明与函数的算法类别有关。
    usable = sorted(
        (item for item in kernel_items + skeleton_items if item["applicability"] != "incompatible" and not weak_hint(item)),
        key=lambda item: (0 if item["kind"] == "kernel" else 1, order[item["applicability"]], -item["score"], item["id"]),
    )

    matched_atoms: List[str] = []
    for _, _, op, _ in kernel_hits[:1] + skeleton_hits[:2]:
        for a in op.get("uses_atoms") or []:
            if a not in matched_atoms:
                matched_atoms.append(a)
    for pid in pb_hits:
        for a in (playbooks.get(pid) or {}).get("uses_atoms") or []:
            if a not in matched_atoms:
                matched_atoms.append(a)
    for item in primitives:
        if item["applicability"] == "partial" and item["header"] not in matched_atoms:
            matched_atoms.append(item["header"])

    short_scalar = insn_count <= 45 and not has_simd and not loop_count and not has_indirect_jump and not fn_info.get("has_calls")
    conflicts = {} if fast_path else resolve_bindings(primitives, facts, fn_info.get("binding_facts") or {}, registry)
    # 可选角色只提示站点，不进入 bindable、manual_candidates 或 primitive 路线。
    advisory = {item["id"] for item in primitives if binding_role(primitive_entry(registry, item["id"])) == ADVISORY_INLINE}
    bindable = sorted(item["id"] for item in primitives if item.get("bindings"))
    manual = sorted(item["id"] for item in skeleton_items + primitives
                    if not fast_path and item["applicability"] == "partial" and not item.get("bindings")
                    and item["id"] not in advisory)
    routes: List[str] = [f"standard-kernel:{item['id']}" for item in full]
    # 建议路线只列名称、操作事实或魔数召回的骨架；仅有 ISA 或 SIMD 信号的骨架留在候选明细里。
    routes += [
        f"skeleton:{item['id']}" for item in skeleton_items
        if item["applicability"] in ("partial", "full", "insufficient") and not weak_hint(item)
    ]
    local_routes = [f"primitive:{name}" for name in bindable]
    routes += local_routes
    routes += [f"playbook:{pid}" for pid in pb_hits]
    routes += [f"contract:{item['id']}" for item in contract_items[:3]]
    if not routes:
        routes.append("short-scalar-plan9" if short_scalar else "c2plan9-isa-synthesize")
    if review:
        routes = [review_route, *local_routes]
    if fn_info.get("gc_pointer_writes"):
        routes.insert(0, "WARN:move-gc-pointer-writes-to-go")

    if review:
        tiers = []
        m_route = c_route = review_route
        m_reason = review + " Keep this entry pending until verified."
        c_reason = ("Verify symbol identity before translating or substituting a reference."
                    if review_route == ADDRESS_REVIEW else
                    "Read references for context only until the missing paths are verified."
                    if review_route == CONTROL_FLOW_REVIEW else
                    "Read platform counterparts for context only. A matching signature does not prove equivalence.")
    else:
        tiers = _recommend_tiers(best_kernel_op if fast_path else None, pb_hits, isa_tags, loop_count, insn_count, has_indirect_jump)
        m_route, m_reason = _select_migration_route(
            kernel_items, skeleton_items, short_scalar, insn_count, fn_info, primitives
        )
        # 局部绑定、短叶或骨架路线不改变编写 C 时可以参照的来源。
        c_route, c_reason = _select_c_seed_route(fn_info, kernel_items)

    return {
        "matched_operator": usable[0]["id"] if usable else None,
        "matched_standard_kernel": matched_standard_kernel,
        "fast_path": fast_path,
        "standard_kernel_sources": std_sources if fast_path else None,
        "selected_kernel": selected_kernel,
        "bindable": bindable,
        "manual_candidates": manual,
        # 函数级的挂起绑定与可选站点摘要，与 bindable、manual_candidates 分开；逐站点记录在 candidates 里。
        "pending_bindings": _local_sites(primitives, "pending_bindings"),
        "advisory_sites": _local_sites(primitives, "advisory_sites"),
        "binding_conflicts": conflicts,
        "matched_skeletons": [item["id"] for item in skeleton_items],
        "matched_playbooks": pb_hits,
        "matched_backlog": [item["id"] for item in contract_items[:3]],
        "matched_atoms": matched_atoms,
        "suggested_routes": routes,
        "recommended_tiers": tiers,
        "migration_route": m_route,
        "migration_reason": m_reason,
        "c_seed_route": c_route,
        "c_seed_reason": c_reason,
        "candidates": kernel_items + skeleton_items + contract_items + primitives,
    }


def _validate_atoms(base: Path, check_json: Callable[[Path], Optional[Any]], errors: List[str]) -> None:
    """校验原子库结构：指令映射表、原语清单/头文件与 ABI 模板文件完整性。"""
    if not (base / "atoms" / "isa-mapping.csv").is_file():
        errors.append("Missing atoms/isa-mapping.csv")

    prim_dir = base / "atoms" / "primitives"
    if not prim_dir.is_dir():
        errors.append("Missing atoms/primitives/")
    else:
        for hf in sorted(prim_dir.glob("*.h")):
            if not hf.with_suffix(".json").is_file():
                errors.append(f"Missing primitive manifest for {hf.relative_to(base)}")
        for jf in sorted(prim_dir.glob("*.json")):
            doc = check_json(jf)
            if isinstance(doc, dict):
                if doc.get("id") != jf.stem:
                    errors.append(f"Primitive id `{doc.get('id')}` != filename stem `{jf.stem}`")
                hdr = doc.get("header")
                if not hdr or not (prim_dir / hdr).is_file():
                    errors.append(f"Primitive header `{hdr}` missing for {jf.name}")
                for entry in doc.get("functions") or []:
                    # 可选的 operations / requires 把原语接到操作事实上，写错会让召回静默失效。
                    if not isinstance(entry, dict) or not entry.get("name"):
                        errors.append(f"Primitive function without a name in {jf.name}")
                        continue
                    if not _is_name_list(entry.get("operations", [])):
                        errors.append(f"Primitive `{entry.get('name')}` operations must be a list of operation names")
                    if not isinstance(entry.get("requires", {}), dict):
                        errors.append(f"Primitive `{entry.get('name')}` requires must be an object")
                    elif any(isinstance(v, dict) and not _valid_range(v) for v in entry.get("requires", {}).values()):
                        errors.append(f"Primitive `{entry.get('name')}` requires an inclusive integer min/max range")
                    elif (not _is_name_list(entry.get("recognition_fields"))
                          or not set(entry.get("recognition_fields") or []) <= entry.get("requires", {}).keys()):
                        errors.append(f"Primitive `{entry.get('name')}` recognition_fields must refer to required facts")
                    # 角色只认声明的两个取值；可选角色没有分析契约就无从核对站点。
                    role = entry.get("binding_role", MANAGED_REGION)
                    if role not in BINDING_ROLES:
                        errors.append(f"Primitive `{entry.get('name')}` binding_role must be one of {', '.join(BINDING_ROLES)}: {role!r}")
                    elif role == ADVISORY_INLINE and not isinstance(entry.get("analysis_binding"), dict):
                        errors.append(f"Primitive `{entry.get('name')}` declares binding_role {ADVISORY_INLINE} without analysis_binding")

    abi_dir = base / "atoms" / "abi-patterns"
    if not abi_dir.is_dir():
        errors.append("Missing atoms/abi-patterns/")
    else:
        for sub in sorted(abi_dir.iterdir()):
            if not sub.is_dir():
                continue
            meta = sub / "meta.json"
            if not meta.is_file():
                errors.append(f"Missing meta.json in {sub.relative_to(base)}")
                continue
            doc = check_json(meta)
            if isinstance(doc, dict):
                if doc.get("id") != sub.name:
                    errors.append(f"ABI pattern id `{doc.get('id')}` != dir `{sub.name}`")
                for f in doc.get("files") or []:
                    if not (sub / f).is_file():
                        errors.append(f"ABI pattern file missing: {sub.relative_to(base)}/{f}")


def _validate_optimizations(
    base: Path, check_json: Callable[[Path], Optional[Any]], errors: List[str]
) -> Tuple[Set[str], Set[str]]:
    """校验优化库（kernels / skeletons / playbooks）并返回已见内核与骨架算子集合。"""
    kernel_ops_seen: Set[str] = set()
    skel_ops_seen: Set[str] = set()

    for kind, parent_rel, op_bucket in (
        ("kernel", "optimizations/kernels", kernel_ops_seen),
        ("skeleton", "optimizations/skeletons", skel_ops_seen),
    ):
        pdir = base / parent_rel
        if not pdir.is_dir():
            errors.append(f"Missing {parent_rel}/")
            continue
        for sub in sorted(pdir.iterdir()):
            if not sub.is_dir():
                continue
            meta = sub / "meta.json"
            if not meta.is_file():
                errors.append(f"Missing meta.json in {sub.relative_to(base)}")
                continue
            doc = check_json(meta)
            if not isinstance(doc, dict):
                continue
            if doc.get("id") != sub.name:
                errors.append(f"{kind} id `{doc.get('id')}` != dir `{sub.name}`")
            op_bucket.add(doc.get("operator_id") or sub.name)
            for atom in doc.get("uses_atoms") or []:
                if not (base / atom).is_file():
                    errors.append(f"Missing atom `{atom}` referenced by {meta.relative_to(base)}")
            if kind == "kernel" or "entry_contracts" not in doc:
                # 骨架声明逐入口合约时，skeleton_functions 会经 _entry_contracts 同步检查。
                try:
                    entry_review(doc)
                except ValueError as exc:
                    errors.append(str(exc))
            if kind == "kernel":
                for tname, tinfo in (doc.get("tiers") or {}).items():
                    if isinstance(tinfo, dict):
                        try:
                            loop_alignment(tinfo)
                            if tinfo.get("slice_mode", "ptr-len") not in tuple(C_SLICE_MODES):
                                raise ValueError("invalid slice_mode")
                            if not isinstance(tinfo.get("strict_fp", False), bool):
                                raise ValueError("strict_fp must be boolean")
                        except ValueError as exc:
                            errors.append(f"{meta.relative_to(base)} tier {tname}: {exc}")
                    src = tinfo.get("src") if isinstance(tinfo, dict) else None
                    if not src or not (sub / src).is_file():
                        errors.append(f"Missing kernel C source `{src}` for tier `{tname}` in {sub.relative_to(base)}")
                    if not (tinfo.get("march") if isinstance(tinfo, dict) else None):
                        errors.append(f"Missing kernel march for tier `{tname}` in {sub.relative_to(base)}")
            else:
                hdr = doc.get("header")
                if not hdr or not (sub / hdr).is_file():
                    errors.append(f"Missing skeleton header `{hdr}` in {sub.relative_to(base)}")
                elif "entry_points" in doc or "entry_contracts" in doc:
                    try:
                        skeleton_functions(sub / hdr, doc)
                    except (OSError, ValueError) as exc:
                        errors.append(str(exc))

    pb_idx = base / "optimizations" / "playbooks" / "index.json"
    if not pb_idx.is_file():
        errors.append("Missing optimizations/playbooks/index.json")
    else:
        pb_doc = check_json(pb_idx)
        if isinstance(pb_doc, dict):
            for pb in pb_doc.get("playbooks") or []:
                pf = pb.get("file") if isinstance(pb, dict) else None
                if not pf or not (pb_idx.parent / pf).is_file():
                    errors.append(f"Missing playbook markdown `{pf}`")
                for atom in pb.get("uses_atoms") or []:
                    if not (base / atom).is_file():
                        errors.append(f"Playbook `{pb.get('id')}` missing atom `{atom}`")
    return kernel_ops_seen, skel_ops_seen


def _validate_operators(
    base: Path,
    check_json: Callable[[Path], Optional[Any]],
    kernel_ops_seen: Set[str],
    skel_ops_seen: Set[str],
    errors: List[str],
) -> None:
    """校验算子库 JSON 字段、别名单一性、引用可达性以及与内核/骨架目录的双向一致性。"""
    ops_dir = base / "operators"
    alias_owners: Dict[str, str] = {}
    implemented_kernels: Set[str] = set()
    implemented_skeletons: Set[str] = set()
    if not ops_dir.is_dir():
        errors.append("Missing operators/")
    else:
        for jf in sorted(ops_dir.glob("*.json")):
            doc = check_json(jf)
            if not isinstance(doc, dict):
                continue
            oid = doc.get("id")
            if oid != jf.stem:
                errors.append(f"Operator id `{oid}` != filename `{jf.stem}`")
            for key in [oid] + list(doc.get("aliases") or []):
                if key in alias_owners and alias_owners[key] != oid:
                    errors.append(f"Duplicate operator alias/id `{key}` in `{oid}` and `{alias_owners[key]}`")
                alias_owners[key] = str(oid)
            fam = doc.get("family")
            status = doc.get("optimization_status")
            ref = doc.get("optimization_ref")
            if fam not in ("kernel", "skeleton", "contract-only"):
                errors.append(f"Invalid family `{fam}` in {jf.name}")
            if status not in ("implemented", "backlog"):
                errors.append(f"Invalid optimization_status `{status}` in {jf.name}")
            if status == "implemented":
                if not ref or not (base / ref / "meta.json").is_file():
                    errors.append(f"Implemented operator `{oid}` has missing optimization_ref `{ref}`")
                elif ref.startswith("optimizations/kernels/"):
                    implemented_kernels.add(oid)
                    _validate_kernel_signature(oid, doc, check_json(base / ref / "meta.json"), errors)
                elif ref.startswith("optimizations/skeletons/"):
                    implemented_skeletons.add(oid)
            pb_ref = doc.get("playbook_ref")
            if pb_ref and not (base / pb_ref).is_file():
                errors.append(f"Operator `{oid}` missing playbook_ref `{pb_ref}`")
            for atom in doc.get("uses_atoms") or []:
                if not (base / atom).is_file():
                    errors.append(f"Operator `{oid}` missing atom `{atom}`")
            tc = doc.get("test_contract")
            if not isinstance(tc, dict) or not tc.get("differential_oracle"):
                errors.append(f"Operator `{oid}` missing test_contract.differential_oracle")
            _validate_applicability(oid, doc.get("applicability"), errors)
            for pat in (doc.get("match_rules") or {}).get("regex_any") or []:
                try:
                    re.compile(pat)
                except re.error as exc:
                    errors.append(f"Invalid regex `{pat}` in {jf.name}: {exc}")
        # 孤儿目录检查只在算子目录存在时有意义；目录缺失时只报缺失，不逐个罗列孤儿。
        for k in sorted(kernel_ops_seen - implemented_kernels):
            errors.append(f"Orphan kernel directory without implemented operator: `{k}`")
        for s in sorted(skel_ops_seen - implemented_skeletons):
            errors.append(f"Orphan skeleton directory without implemented operator: `{s}`")


def _validate_kernel_signature(operator_id: str, operator: Dict[str, Any], meta: Any, errors: List[str]) -> None:
    """已实现内核的算子 go_sig 必须是单个可解析的 Go 签名，并与实现（meta.json）拥有的签名一致。

    匹配器按实现的签名判断能否替换整个函数，算子里的说明文字不能代替它。
    """
    if parse_go_signature(operator.get("go_sig")) is None:
        errors.append(f"Kernel operator `{operator_id}` go_sig is not a single Go signature: {operator.get('go_sig')!r}")
        return
    if isinstance(meta, dict):
        declaration = parse_go_signature(meta.get("go_sig"))
        if ("same_array_params" in meta and (type(meta["same_array_params"]) is not bool
                or (meta["same_array_params"] and not _uniform_array_signature(declaration)))):
            errors.append(f"Kernel {operator_id} same_array_params needs uniform fixed-width unsigned array pointers and no results")
        if ("native_int_result" in meta and (type(meta["native_int_result"]) is not bool
                or (meta["native_int_result"] and (declaration or {}).get("results") != ["int64"]))):
            errors.append(f"Kernel {operator_id} native_int_result requires a boolean and a single int64 result")
        tiers = meta.get("tiers") or {}
        if isinstance(tiers, dict) and any(isinstance(v, dict) and "c_func" in v for v in tiers.values()):
            for name, tier in tiers.items():
                if not isinstance(tier, dict) or not isinstance(tier.get("c_func"), str) or not re.fullmatch(
                        r"[A-Za-z_][A-Za-z0-9_]*", tier["c_func"]):
                    errors.append(f"Kernel {operator_id} tier {name} requires a C entry name in c_func")
        if declaration is None:
            errors.append(f"Kernel `{operator_id}` meta.json go_sig is not a single Go signature: {meta.get('go_sig')!r}")
        elif compare_go_signatures(operator["go_sig"], meta["go_sig"])["verdict"] != "compatible":
            errors.append(
                f"Kernel operator `{operator_id}` go_sig differs from its implementation meta.json: "
                f"{operator.get('go_sig')!r} vs {meta.get('go_sig')!r}"
            )


def _scan_banned_tokens(base: Path, errors: List[str]) -> None:
    """严格模式下扫描三库文本资产，拦截硬编码开源项目名污染。"""
    for scan_root in (base / "atoms", base / "operators", base / "optimizations"):
        if not scan_root.exists():
            continue
        for fp in scan_root.rglob("*"):
            if not fp.is_file() or fp.suffix not in (".json", ".md", ".h", ".c", ".csv"):
                continue
            txt_l = fp.read_text(encoding="utf-8", errors="ignore").lower()
            for bad in BANNED_REPO_TOKENS:
                if bad in txt_l:
                    errors.append(f"Banned project token `{bad}` found in {fp.relative_to(base)}")


def validate_registry(assets_dir: Optional[Path] = None, strict: bool = False) -> Tuple[bool, List[str], Dict[str, Any]]:
    """校验三库资产的结构完整性、ID 双向一致性与交叉引用，返回 `(是否通过, 错误列表, 统计)`。"""
    resolved = resolve_target_assets(assets_dir)
    if resolved is None:
        raise FileNotFoundError("未提供 --assets-dir 且未设置 PLAN9_TARGET_ASSETS")
    base = resolved
    errors: List[str] = []

    def _check_json_file(p: Path) -> Optional[Any]:
        """读取并检查单个资产 JSON 文件的语法与 schema_version。"""
        try:
            doc = _load_json(p)
        except (OSError, ValueError) as exc:
            errors.append(f"Invalid JSON in {p.relative_to(base)}: {exc}")
            return None
        if isinstance(doc, dict) and doc.get("schema_version") != REQUIRED_SCHEMA_VERSION:
            errors.append(f"Expected schema_version={REQUIRED_SCHEMA_VERSION} in {p.relative_to(base)}")
        return doc

    _validate_atoms(base, _check_json_file, errors)
    kernel_ops_seen, skel_ops_seen = _validate_optimizations(base, _check_json_file, errors)
    _validate_operators(base, _check_json_file, kernel_ops_seen, skel_ops_seen, errors)
    if strict:
        _scan_banned_tokens(base, errors)

    # 容错汇总统计，避免前文已登记损坏 JSON 时此处再次抛 JSONDecodeError 中断返回。
    reg = load_registry(base, tolerate_errors=True)
    if strict and not errors:
        try:
            import plan9_patterns
            program = plan9_patterns.load_patterns(ANALYSIS_ASSETS_DIR)
            plan9_patterns.analysis_bindings(program, reg)
        except (OSError, ValueError, AttributeError, KeyError, TypeError) as exc:
            errors.append(f"Invalid analysis assets: {exc}")
    stats = {
        "primitives": len(reg["atoms"]["primitives"]),
        "abi_patterns": len(reg["atoms"]["abi_patterns"]),
        "isa_mapping_rows": reg["atoms"]["isa_mapping_rows"],
        "operators_total": len(reg["operators"]),
        "operators_implemented": sum(1 for o in reg["operators"].values() if o.get("optimization_status") == "implemented"),
        "operators_backlog": sum(1 for o in reg["operators"].values() if o.get("optimization_status") == "backlog"),
        "kernels": len(reg["optimizations"]["kernels"]),
        "skeletons": len(reg["optimizations"]["skeletons"]),
        "playbooks": len(reg["optimizations"]["playbooks"]),
    }
    return len(errors) == 0, errors, stats


def _cmd_validate(assets_dir: Path, args: argparse.Namespace) -> int:
    """执行 validate 子命令并按 `--json` 输出校验结果。"""
    ok, errors, stats = validate_registry(assets_dir, strict=args.strict)
    payload = {"ok": ok, "error_count": len(errors), "errors": errors, "stats": stats}
    if args.json:
        sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    else:
        print(f"validate ok={ok} errors={len(errors)} stats={json.dumps(stats)}")
        for e in errors:
            print(f"  ERROR: {e}", file=sys.stderr)
    return 0 if ok else 1


def _cmd_catalog(reg: Dict[str, Any], args: argparse.Namespace) -> int:
    """执行 catalog 子命令：按领域与实现状态过滤输出三库清单 JSON。"""
    ops = []
    for oid, doc in sorted(reg["operators"].items()):
        if args.domain and doc.get("domain") != args.domain:
            continue
        if args.status and doc.get("optimization_status") != args.status:
            continue
        ops.append({
            "id": oid,
            "aliases": doc.get("aliases") or [],
            "domain": doc.get("domain"),
            "family": doc.get("family"),
            "optimization_status": doc.get("optimization_status"),
            "optimization_ref": doc.get("optimization_ref"),
            "playbook_ref": doc.get("playbook_ref"),
        })
    payload = {
        "atoms": {
            "isa_mapping_rows": reg["atoms"]["isa_mapping_rows"],
            "primitives": sorted(reg["atoms"]["primitives"].keys()),
            "abi_patterns": sorted(reg["atoms"]["abi_patterns"].keys()),
        },
        "operators": ops,
        "optimizations": {
            "kernels": sorted(reg["optimizations"]["kernels"].keys()),
            "skeletons": sorted(reg["optimizations"]["skeletons"].keys()),
            "playbooks": sorted(reg["optimizations"]["playbooks"].keys()),
        },
    }
    sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return 0


def _cmd_match(reg: Dict[str, Any], args: argparse.Namespace) -> int:
    """执行 match 子命令：从 briefs JSON 或命令行特征参数匹配算子与手册。"""
    if args.brief_json:
        doc = _load_json(args.brief_json)
        rows = doc.get("briefs") or [doc] if isinstance(doc, dict) else [doc]
        results, isa_tags = [], []
        for b in rows:
            info = fn_info_from_brief_row(b)
            match = match_function(info, reg)
            # 与摘要行的 JSON 表示保持一致：没有可直用内核时源码表为空对象，而不是 None。
            match["standard_kernel_sources"] = match["standard_kernel_sources"] or {}
            isa_tags.append(list(info.get("isa_tags") or []))
            results.append({"function_id": b.get("function_id"), "symbol": b.get("symbol", ""), "file": b.get("file", ""), **match})
        # 已选资产、既有路线和变体角色都不沿用输入：每行按事实复算，变体只由完整分组的归组规则得出。
        replay_variant_routes(doc, results, isa_tags)
        for result in results:
            result.setdefault("variant_role", None)
        sys.stdout.write(json.dumps({"matches": results}, indent=2, ensure_ascii=False) + "\n")
        return 0

    fn_info = {
        "symbol": args.symbol or args.go_name,
        "go_name": args.go_name or args.symbol,
        "pkg_name": args.pkg_name,
        "go_sig": args.go_sig,
        "isa_tags": [s.strip() for s in args.isa_tags.split(",") if s.strip()],
        "amd64_signals": [s.strip() for s in args.amd64_signals.split(",") if s.strip()],
        "magic_constants": [{"meaning": m.strip(), "value": ""} for m in args.magic.split(",") if m.strip()],
        "opcodes": [s.strip() for s in args.opcodes.split(",") if s.strip()],
        "natural_loop_count": args.loops,
        "instruction_count": args.insns,
        "mem_pattern": args.mem_pattern,
        "facts": json.loads(args.facts) if args.facts else [],
        "observable": json.loads(args.observable) if getattr(args, "observable", "") else {},
    }
    sys.stdout.write(json.dumps(match_function(fn_info, reg), indent=2, ensure_ascii=False) + "\n")
    return 0


def _is_name_list(value: Any) -> bool:
    """判断值是否为纯字符串列表（缺省或 null 视为空列表）。"""
    return value is None or (isinstance(value, list) and all(isinstance(item, str) for item in value))


def _validate_applicability(operator_id: str, spec: Any, errors: List[str]) -> None:
    """校验算子可选的 applicability 声明：键名与取值类型必须符合约定，避免拼写错误让检查静默跳过。"""
    if spec is None:
        return
    if not isinstance(spec, dict):
        errors.append(f"Operator `{operator_id}` applicability must be an object")
        return
    for key in spec:
        if key not in APPLICABILITY_KEYS:
            errors.append(f"Unknown applicability key `{key}` in operator `{operator_id}`")
    for key in ("requires_isa", "requires_operations", "conflict_operations", "operations", "forbids", "requires_observable", "requires_patterns"):
        if key in spec and not _is_name_list(spec[key]):
            errors.append(f"Operator `{operator_id}` applicability.{key} must be a list of names")
    if "requires_facts" in spec and not isinstance(spec["requires_facts"], dict):
        errors.append(f"Operator `{operator_id}` applicability.requires_facts must be an object")
    elif any(isinstance(v, dict) and not _valid_range(v) for v in spec.get("requires_facts", {}).values()):
        errors.append(f"Operator `{operator_id}` requires an inclusive integer min/max range")
    if "requires_any" in spec and not (
        isinstance(spec["requires_any"], list) and all(isinstance(profile, dict) and profile for profile in spec["requires_any"])
    ):
        errors.append(f"Operator `{operator_id}` applicability.requires_any must be a list of non-empty objects")
    if "requires_observable" in spec and _is_name_list(spec["requires_observable"]):
        for name in spec["requires_observable"]:
            if name not in OBSERVABLE_CHECKS:
                errors.append(f"Unknown observable check `{name}` in operator `{operator_id}`")
    if "table_elem_bits" in spec and not isinstance(spec["table_elem_bits"], dict):
        errors.append(f"Operator `{operator_id}` applicability.table_elem_bits must be an object")
    if "coverage" in spec and spec["coverage"] not in ("full", "partial"):
        errors.append(f"Operator `{operator_id}` applicability.coverage must be full or partial")


def main() -> int:
    """命令行入口：解析参数并分发到 validate / catalog / match 子命令。"""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--assets-dir", type=Path, default=default_assets_dir(), help="Path to external target assets directory (or set PLAN9_TARGET_ASSETS)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_val = sub.add_parser("validate", help="Validate 3-library schema, files, and cross-references")
    p_val.add_argument("--strict", action="store_true", help="Also scan for banned project-specific names")
    p_val.add_argument("--json", action="store_true", help="Emit structured JSON output")

    p_cat = sub.add_parser("catalog", help="List atoms, operators, and optimizations")
    p_cat.add_argument("--domain", help="Filter operators by domain")
    p_cat.add_argument("--status", choices=["implemented", "backlog"], help="Filter operators by optimization_status")
    p_cat.add_argument("--json", action="store_true", help="Emit JSON catalog")

    p_mat = sub.add_parser("match", help="Match a function profile or briefs/cpg JSON against operators & playbooks")
    p_mat.add_argument("--brief-json", type=Path, help="Existing briefs.json to re-match")
    p_mat.add_argument("--symbol", default="", help="Assembly symbol or function name")
    p_mat.add_argument("--go-name", default="", help="Go function name")
    p_mat.add_argument("--pkg-name", default="", help="Go package name")
    p_mat.add_argument("--go-sig", default="", help="Go signature")
    p_mat.add_argument("--isa-tags", default="", help="Comma-separated ISA tags (e.g. AVX2,CRC32)")
    p_mat.add_argument("--amd64-signals", default="", help="Comma-separated amd64_idioms / signals")
    p_mat.add_argument("--magic", default="", help="Comma-separated magic meanings (e.g. CRC32C-Castagnoli)")
    p_mat.add_argument("--opcodes", default="", help="Comma-separated opcodes")
    p_mat.add_argument("--loops", type=int, default=0, help="Natural loop count")
    p_mat.add_argument("--insns", type=int, default=30, help="Instruction count")
    p_mat.add_argument("--mem-pattern", default="", help="Memory pattern of the function (e.g. read-only-indexed)")
    p_mat.add_argument("--facts", default="", help='JSON list of operation facts, e.g. [{"operation":"hash-table-index","hash":"crc32c"}]')
    p_mat.add_argument("--observable", default="", help="JSON object of per-exit return analysis from a brief row's `observable`")
    p_mat.add_argument("--json", action="store_true", help="Emit JSON output")

    args = ap.parse_args()
    if args.assets_dir is None:
        ap.error("--assets-dir is required unless PLAN9_TARGET_ASSETS is set")
    assets_dir = args.assets_dir.resolve()
    if args.cmd == "validate":
        return _cmd_validate(assets_dir, args)
    reg = load_registry(assets_dir)
    if args.cmd == "catalog":
        return _cmd_catalog(reg, args)
    return _cmd_match(reg, args)


if __name__ == "__main__":
    raise SystemExit(main())
