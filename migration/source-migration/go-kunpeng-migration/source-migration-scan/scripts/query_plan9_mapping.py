#!/usr/bin/env python3
"""Read-only lookup of conditional Plan9 mapping records; never emits code."""

import argparse
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path
import re
import sys


DEFAULT_CSV = Path(__file__).resolve().parent.parent / "references" / "go-plan9-amd64-arm64-mapping.csv"
MNEMONIC_INDEX_NAME = "go-plan9-amd64-mnemonics.json"
MNEMONIC = re.compile(r"[A-Z][A-Z0-9_]*")
INSTRUCTION_TOKEN = re.compile(r"(?P<mnemonic>[A-Z][A-Z0-9_]*)(?:\.[A-Z][A-Z0-9_]*)*")
INSTRUCTION_PREFIXES = {"LOCK", "REP", "REPE", "REPNE", "REPN"}
FIELDS = (
    "id", "section", "amd64_plan9", "category", "category_name",
    "arm64_plan9_or_expansion", "conditions", "evidence_ids", "evidence_urls",
    "go_version", "go_commit", "vector_route_id", "target_preference",
    "sve2_category", "sve2_route", "sve_category", "sve_route", "neon_category",
    "neon_route", "vector_route_conditions", "vector_evidence_ids",
    "vector_evidence_urls", "vector_go_version", "vector_go_commit", "parent_id",
)
SEARCH_FIELDS = (
    "id", "section", "amd64_plan9", "arm64_plan9_or_expansion", "conditions",
    "vector_route_id", "sve2_route", "sve_route", "neon_route", "vector_route_conditions",
)
NOTICE = (
    "D/E/U 是资料中的条件化规则分类，不是转换器支持状态或已验证结论。"
    "助记符命中定位待核对的规则；使用前须读取 Markdown 共同前提、完整条件、父子规则和证据，"
    "再按实际工具链与目标 CPU 验证。SVE2>SVE>NEON 仅是候选顺序。"
)


def load_records(path):
    """CSV parsing preserves multiline evidence/route cells and UTF-8 BOM."""
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        missing = set(FIELDS) - set(reader.fieldnames or [])
        if missing:
            raise ValueError("CSV 缺少字段: " + ", ".join(sorted(missing)))
        records = list(reader)
    seen = set()
    for row in records:
        if None in row or any(value is None for value in row.values()):
            raise ValueError("CSV 记录列数不完整: " + str(row.get("id")))
        identifier = row["id"]
        if not identifier or identifier in seen:
            raise ValueError("CSV 条目 ID 为空或重复: " + identifier)
        seen.add(identifier)
        if row["category"] not in {"D", "E", "U"}:
            raise ValueError("CSV 主分类无效: " + identifier)
        for route in ("sve2", "sve", "neon"):
            if row[route + "_category"] not in {"", "D", "E", "U"}:
                raise ValueError("CSV 路线分类无效: " + identifier)
    for row in records:
        if row["parent_id"] and (row["parent_id"] not in seen or row["parent_id"] == row["id"]):
            raise ValueError("CSV 父项不存在或自引用: " + row["id"])
    by_id = {row["id"]: row for row in records}
    for row in records:
        chain = set()
        current = row["id"]
        while current:
            if current in chain:
                raise ValueError("CSV 父链存在循环: " + row["id"])
            chain.add(current)
            current = by_id[current]["parent_id"]
    return records


def load_mnemonic_index(path, records):
    """Invert the reviewed source-form keys without indexing explanatory prose."""
    with path.open(encoding="utf-8") as source:
        document = json.load(source)
    if not isinstance(document, dict) or document.get("schema_version") != 1:
        raise ValueError("指令索引需要 schema_version=1")
    by_id = document.get("mnemonics_by_id")
    if not isinstance(by_id, dict):
        raise ValueError("指令索引缺少 mnemonics_by_id")
    expected = {row["id"] for row in records}
    missing, extra = expected - by_id.keys(), by_id.keys() - expected
    if missing or extra:
        raise ValueError(
            f"指令索引与 CSV 的 ID 不一致。缺失: {', '.join(sorted(missing)) or '-'}"
            f"。多余: {', '.join(sorted(extra)) or '-'}"
        )
    index = defaultdict(set)
    for identifier, keys in by_id.items():
        if (not isinstance(keys, list)
                or any(not isinstance(key, str) or not MNEMONIC.fullmatch(key) for key in keys)
                or len(set(keys)) != len(keys)):
            raise ValueError("指令索引包含无效或重复的助记符: " + identifier)
        for key in keys:
            index[key].add(identifier)
    return index


def query_mnemonic(query):
    """Read the mnemonic from a bare key or one Plan 9 source line."""
    source = query.partition("//")[0].strip()
    source = re.sub(r"^(?:[^\s:]+:\s*)+", "", source)
    tokens = [token for token in re.split(r"[\s;]+", source.upper()) if token]
    for index, token in enumerate(tokens):
        if token in INSTRUCTION_PREFIXES and index + 1 < len(tokens):
            continue
        instruction = INSTRUCTION_TOKEN.fullmatch(token)
        if instruction:
            return instruction["mnemonic"]
        break
    raise ValueError("请用 --query 输入完整助记符或单条 Plan 9 指令，文字检索使用 --text")


def select_records(records, identifiers=(), query=None, category=None, route=None, route_category=None,
                   *, text=None, mnemonic_index_path=None):
    known = {row["id"] for row in records}
    unknown = set(identifiers) - known
    if unknown:
        raise ValueError("不存在的条目 ID: " + ", ".join(sorted(unknown)))
    wanted = set(identifiers)
    needle = text.casefold() if text else None
    query_ids = None
    if query is not None:
        queries = [query] if isinstance(query, str) else query
        keys = {query_mnemonic(item) for item in queries}
        query_ids = keys & known
        mnemonics = keys - known
        if mnemonics:
            index_path = mnemonic_index_path or DEFAULT_CSV.with_name(MNEMONIC_INDEX_NAME)
            mnemonic_index = load_mnemonic_index(index_path, records)
            for mnemonic in mnemonics:
                query_ids.update(mnemonic_index.get(mnemonic, ()))
    route_field = route.lower() + "_category" if route else None
    selected = []
    for row in records:
        if wanted and row["id"] not in wanted:
            continue
        if query_ids is not None and row["id"] not in query_ids:
            continue
        if needle and not any(needle in row[field].casefold() for field in SEARCH_FIELDS):
            continue
        if category and row["category"] != category:
            continue
        if route_field and not row[route_field]:
            continue
        if route_category and row[route_field] != route_category:
            continue
        selected.append(row)
    return selected


def summarize(records):
    return {
        "records": len(records),
        "categories": dict(sorted(Counter(row["category"] for row in records).items())),
        "sections": dict(sorted(Counter(row["section"] for row in records).items())),
        "vector_records": sum(bool(row["vector_route_id"]) for row in records),
        "vector_route_groups": len({row["vector_route_id"] for row in records if row["vector_route_id"]}),
        "route_categories": {
            route.upper(): dict(sorted(Counter(row[route + "_category"] for row in records if row[route + "_category"]).items()))
            for route in ("sve2", "sve", "neon")
        },
        "child_records": sum(bool(row["parent_id"]) for row in records),
        "distinct_parents": len({row["parent_id"] for row in records if row["parent_id"]}),
    }


def lookup_result(records, selected, limit):
    shown = selected[:limit]
    by_id = {row["id"]: row for row in records}
    children = defaultdict(list)
    for row in records:
        if row["parent_id"]:
            children[row["parent_id"]].append(row["id"])
    shown_ids = {row["id"] for row in shown}
    # A child may refine another child; return the entire prerequisite chain.
    parents = []
    included = set(shown_ids)
    for row in shown:
        parent = row["parent_id"]
        while parent:
            if parent not in included:
                parents.append(parent)
                included.add(parent)
            parent = by_id[parent]["parent_id"]
    related = [by_id[identifier] for identifier in parents]
    return {
        "total": len(selected),
        "returned": len(shown),
        "truncated": len(shown) < len(selected),
        "records": shown,
        "related_parents": related,
        "relationships": {
            row["id"]: {"parent_id": row["parent_id"], "child_ids": children[row["id"]]}
            for row in shown + related
        },
    }


def positive_int(value):
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("必须为正整数")
    return parsed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV, help="语料路径；默认使用 Skill 自带 CSV")
    parser.add_argument("--id", action="append", nargs="+", type=str.upper, default=[], help="精确 ID，可重复指定或一次提供多个")
    search = parser.add_mutually_exclusive_group()
    search.add_argument("--query", action="append",
                        help="精确查询完整 amd64 助记符或单条 Plan 9 指令，可重复指定")
    search.add_argument("--text", help="按说明、条件或路线进行不区分大小写的子串检索")
    parser.add_argument("--mnemonic-index", type=Path,
                        help="--query 的索引；默认使用 CSV 同目录中的 " + MNEMONIC_INDEX_NAME)
    parser.add_argument("--category", type=str.upper, choices=("D", "E", "U"), help="主分类")
    parser.add_argument("--route", type=str.upper, choices=("SVE2", "SVE", "NEON"), help="仅保留包含该向量路线的记录")
    parser.add_argument("--route-category", type=str.upper, choices=("D", "E", "U"), help="指定路线的分类，与主分类独立")
    parser.add_argument("--limit", type=positive_int, default=10, help="最多返回的直接命中数，默认 10；关联父项另附")
    parser.add_argument("--stats", action="store_true", help="仅输出完整语料及筛选结果统计，不输出记录")
    args = parser.parse_args(argv)
    if args.route_category and not args.route:
        parser.error("--route-category 必须与 --route 一起使用")
    identifiers = list(dict.fromkeys(identifier for group in args.id for identifier in group))
    try:
        records = load_records(args.csv)
        index_path = args.mnemonic_index or args.csv.with_name(MNEMONIC_INDEX_NAME)
        selected = select_records(records, identifiers, args.query, args.category, args.route, args.route_category,
                                  text=args.text, mnemonic_index_path=index_path)
    except (OSError, UnicodeError, csv.Error, ValueError) as error:
        parser.exit(2, "语料检索失败: " + str(error) + "\n")
    query_filter = args.query[0] if args.query and len(args.query) == 1 else args.query
    output = {
        "source": str(args.csv.resolve()),
        "notice": NOTICE,
        "filters": {"ids": identifiers, "query": query_filter, "text": args.text,
                    "category": args.category, "route": args.route, "route_category": args.route_category},
    }
    if args.stats:
        output.update({"corpus_stats": summarize(records), "matched_stats": summarize(selected)})
    else:
        output.update(lookup_result(records, selected, args.limit))
    json.dump(output, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
