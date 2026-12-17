#!/usr/bin/env python3
"""校验汇编控制流图 JSON 并将各函数渲染为可读的 Mermaid 分图 Markdown 文档。"""

import argparse
from collections import Counter, defaultdict
from html import escape
import json
from pathlib import Path
import re

FENCE = chr(96) * 3
EDGE_KINDS = ("taken", "fallthrough", "jump", "call", "next", "return", "trap", "unresolved")
DEFAULT_BLOCKS_PER_DIAGRAM = 24


def items(record, key):
    """安全取出记录中的列表字段；缺失或 None 返回空列表，非列表类型抛 ValueError。"""
    value = record.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{key} must contain an array or null")
    return value


def display(value, fallback="未记录"):
    """将空值转为默认中文占位文本，其余值转为字符串。"""
    return fallback if value is None or value == "" else str(value)


def html(value):
    """转义 HTML 特殊字符、表格竖线与换行，供 Markdown 表格与标题安全嵌入。"""
    return escape(display(value), quote=True).replace("|", "&#124;").replace("\n", " ")


def code(value):
    """将值经 HTML 转义后包裹在行内 `<code>` 标签中。"""
    return f"<code>{html(value)}</code>"


def mermaid(value):
    """在 HTML 转义基础上进一步转义方括号、反引号与回车，确保 Mermaid 节点语法合法。"""
    return (
        html(value).replace("[", "&#91;").replace("]", "&#93;")
        .replace(chr(96), "&#96;").replace("\r", " ")
    )


def path_line(path, first, last=None):
    """格式化 `文件路径:起止行号` 位置字符串。"""
    path = display(path)
    if not first:
        return path
    return f"{path}:{first}–{last}" if last and last != first else f"{path}:{first}"


def block_order(block):
    """返回基本块按源码起止行号与块 ID 的确定性排序键。"""
    return (block.get("start_line") or 0, block.get("end_line") or 0, block["id"])


def edge_order(edge):
    """返回控制流边按行号、边类型、助记符与目标的确定性排序键。"""
    return (
        edge.get("line") or 0, EDGE_KINDS.index(edge["kind"]),
        edge.get("opcode") or "", edge.get("target") or "", edge.get("to") or "",
    )


def collect(function):
    """校验函数内基本块与边的完整性（唯一 ID、有效入口与起止目标），返回有序结构。"""
    blocks = sorted(items(function, "blocks"), key=block_order)
    by_id = {}
    for block in blocks:
        block_id = block["id"]
        if not isinstance(block_id, str) or not block_id or block_id in by_id:
            raise ValueError(f"invalid or duplicate block ID {block_id!r}")
        by_id[block_id] = block
        first, last = block.get("start_line"), block.get("end_line")
        if first and last and first > last:
            raise ValueError(f"reversed source range in {block_id!r}")
    entry = function.get("entry")
    if (blocks or entry) and entry not in by_id:
        raise ValueError(f"entry references an unknown block {entry!r}")

    outbound = defaultdict(list)
    for edge in items(function, "edges"):
        origin, target = edge.get("from"), edge.get("to")
        if origin not in by_id:
            raise ValueError(f"edge references an unknown source block {origin!r}")
        if target and target not in by_id:
            raise ValueError(f"edge references an unknown target block {target!r}")
        kind = edge["kind"]
        if kind not in EDGE_KINDS:
            raise ValueError(f"unknown edge kind {kind!r}")
        if target and kind in {"return", "trap", "unresolved"}:
            raise ValueError(f"{kind} edge unexpectedly points to block {target!r}")
        outbound[origin].append(edge)
    for edges in outbound.values():
        edges.sort(key=edge_order)
    return blocks, by_id, outbound


def edge_opcode(edge, source, siblings):
    """推断控制流边对应的分支/跳转助记符，缺省时从同行 taken 边或源块末尾指令补齐。"""
    if edge.get("opcode"):
        return edge["opcode"]
    for sibling in siblings:
        if sibling["kind"] == "taken" and sibling.get("opcode") and sibling.get("line") == edge.get("line"):
            return sibling["opcode"]
    instructions = items(source, "instructions")
    return next(
        (instruction.get("op") for instruction in reversed(instructions)
         if instruction.get("line") == edge.get("line") and instruction.get("op")),
        instructions[-1].get("op") if instructions else "",
    ) or ""


def edge_label(edge, source, siblings):
    """按边类型生成中文可读的 Mermaid 边标注文本。"""
    kind = edge["kind"]
    op = edge_opcode(edge, source, siblings)
    target = edge.get("target")
    if kind == "taken":
        return f"{op} 成立".strip() + (f" · {target}" if target else "")
    if kind == "fallthrough":
        return f"{op} 不成立".strip()
    if kind == "return":
        return op or "RET"
    if kind == "trap":
        return op or "TRAP"
    if kind in {"jump", "call"}:
        return (op or ("CALL" if kind == "call" else "JMP")) + (f" · {target}" if target else "")
    if kind == "unresolved":
        return (op or "转移") + (f" · {target}" if target else "")
    return ""


def unresolved(edge):
    """判断控制流边是否属于未解析转移（类型为 unresolved 或带 unresolved_reason）。"""
    return edge["kind"] == "unresolved" or bool(edge.get("unresolved_reason"))


def short_lines(block):
    """将基本块起止行号压缩为 `L起–止` 或 `L行` 短标签。"""
    first = block.get("start_line")
    last = block.get("end_line")
    return f"L{first}–{last}" if first and last and first != last else f"L{first}" if first else "行号未记录"


def diagram(lines, function, visible, all_blocks, outbound, ids):
    """将当前分片内可见的基本块及跨分片/外部/未解析边界边渲染为一段 Mermaid 流程图。"""
    visible_ids = {block["id"] for block in visible}
    lines.extend(("", FENCE + "mermaid", "flowchart TD"))

    def emit(statement):
        """以统一缩进追加一条 Mermaid 语句。"""
        lines.append("  " + statement)

    for block in visible:
        block_id = block["id"]
        tags = sorted(set(items(block, "labels")))
        short_tags = ", ".join(tags)
        if len(short_tags) > 58:
            short_tags = short_tags[:55] + "…"
        label = f"{block_id} · {short_lines(block)}"
        if short_tags:
            label += f" · {short_tags}"
        emit(f'{ids[block_id]}["{mermaid(label)}"]')

    entry = function.get("entry")
    if entry in visible_ids:
        emit('ENTRY(["ENTRY"])')
        emit(f"ENTRY --> {ids[entry]}")

    boundary_blocks = {}
    marked_targets = {}
    has_exit = False
    has_trap = False
    for source in visible:
        source_id = source["id"]
        siblings = outbound[source_id]
        for edge in siblings:
            target = edge.get("to")
            kind = edge["kind"]
            label = edge_label(edge, source, siblings)
            if target in visible_ids:
                destination = ids[target]
            elif target:
                if target not in boundary_blocks:
                    boundary_blocks[target] = f"X{len(boundary_blocks) + 1}"
                    text = f"接续 {target} · {short_lines(all_blocks[target])}"
                    emit(f'{boundary_blocks[target]}(["{mermaid(text)}"])')
                destination = boundary_blocks[target]
            elif kind in {"return", "fallthrough", "next"} and not unresolved(edge):
                if not has_exit:
                    emit('EXIT(["EXIT"])')
                    has_exit = True
                destination = "EXIT"
            elif kind == "trap":
                if not has_trap:
                    emit('TRAP{{"TRAP"}}')
                    has_trap = True
                destination = "TRAP"
            else:
                external = not unresolved(edge) and bool(edge.get("target"))
                key = (external, edge.get("target") or label or "目标未记录")
                if key not in marked_targets:
                    marker = f"T{len(marked_targets) + 1}"
                    marked_targets[key] = marker
                    text = f"{'外部目标' if external else '未解析目标'} · {key[1]}"
                    if external:
                        emit(f'{marker}(["{mermaid(text)}"])')
                    else:
                        emit(f'{marker}{{"{mermaid(text)}"}}')
                destination = marked_targets[key]

            if unresolved(edge):
                if kind in {"taken", "fallthrough"}:
                    emit(f'{ids[source_id]} -.->|"{mermaid(label)}"| {destination}')
                else:
                    emit(f"{ids[source_id]} -.-> {destination}")
            elif label:
                emit(f'{ids[source_id]} -->|"{mermaid(label)}"| {destination}')
            else:
                emit(f"{ids[source_id]} --> {destination}")
    lines.extend((FENCE, ""))


def edge_totals(counts, unresolved_count):
    """格式化各类型控制流边与未解析转移的中文统计汇总句。"""
    return (
        f"条件成立 {counts['taken']}，条件不成立 {counts['fallthrough']}，"
        f"跳转 {counts['jump']}，顺序边 {counts['next']}，"
        f"返回 {counts['return']}，目标未解析 {unresolved_count}"
    ) + (f"，调用 {counts['call']}" if counts["call"] else "") + (f"，陷入 {counts['trap']}" if counts["trap"] else "")


def function_order(function):
    """返回函数按文件名、行号、名称与 ID 的确定性排序键。"""
    return (
        function.get("file") or "", function.get("line") or 0,
        function.get("name") or "", function["id"],
    )


def render_function(lines, function, block_limit, heading_level):
    """渲染单个汇编函数的概览、按块数切分的 Mermaid 控制流图及未解析转移明细表。"""
    name = function.get("name") or function["id"]
    filename = function.get("file")
    try:
        blocks, by_id, outbound = collect(function)
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError(f"{path_line(filename, function.get('line'))} ({name}): {error}") from error

    ordered_edges = [edge for block in blocks for edge in outbound[block["id"]]]
    totals = Counter(edge["kind"] for edge in ordered_edges)
    unresolved_edges = [edge for edge in ordered_edges if unresolved(edge)]
    low = function.get("line") or (blocks[0].get("start_line") if blocks else None)
    high = max((block.get("end_line") or block.get("start_line") or 0 for block in blocks), default=0)
    lines.extend((
        "", f"{'#' * heading_level} {code(name)}", "",
        f"源码 {code(path_line(filename, low, high))}，{len(blocks)} 个基本块，{len(ordered_edges)} 条边记录。",
        "", f"{edge_totals(totals, len(unresolved_edges))}。",
    ))
    if not blocks:
        lines.extend(("", "没有提取到基本块。"))
        return
    ids = {
        block["id"]: block["id"] if re.fullmatch(r"b[0-9]+", block["id"]) else f"BNode{index}"
        for index, block in enumerate(blocks, 1)
    }
    segmented = len(blocks) > block_limit
    if segmented:
        lines.extend(("", "基本块按源码顺序分图。同一个基本块 ID 在分图与 JSON 中保持一致。"))
    for offset in range(0, len(blocks), block_limit):
        group = blocks[offset:offset + block_limit]
        if segmented:
            lines.extend(("", f"{'#' * (heading_level + 1)} {html(group[0]['id'])}–{html(group[-1]['id'])}"))
        diagram(lines, function, group, by_id, outbound, ids)

    if unresolved_edges:
        lines.extend((
            "", f"{'#' * (heading_level + 1)} 未解析的转移", "",
            "| 源码位置 | 来自 | 指令 | 目标线索 | 原因 |", "| --- | --- | --- | --- | --- |",
        ))
        for edge in unresolved_edges:
            source_id = edge["from"]
            source = by_id[source_id]
            op = edge_opcode(edge, source, outbound[source_id])
            position = path_line(filename, edge.get("line") or source.get("end_line"))
            lines.append(
                f"| {code(position)} | {code(source_id)} | {code(op)} | "
                f"{code(edge.get('target'))} | {html(edge.get('unresolved_reason'))} |"
            )


def render(data, block_limit=DEFAULT_BLOCKS_PER_DIAGRAM):
    """校验整份 CFG 数据并渲染包含元信息、文件哈希、提取诊断与各架构函数图的完整 Markdown。"""
    functions = sorted(items(data, "functions"), key=function_order)
    archs = [arch.strip() for arch in (data.get("goarch") or "").split(",") if arch.strip()]
    groups = defaultdict(list)
    identities = set()
    for function in functions:
        identity = function["id"]
        arch = function.get("goarch") or (archs[0] if len(archs) == 1 else "")
        if not isinstance(identity, str) or not identity or (arch, identity) in identities:
            raise ValueError("function IDs must be unique, nonempty strings within an architecture")
        if len(archs) > 1 and arch not in archs:
            raise ValueError(f"function {identity!r} is missing its architecture or has an unknown one")
        identities.add((arch, identity))
        groups[arch].append(function)
    files = sorted(set(items(data, "files")))
    all_edges = [edge for function in functions for edge in items(function, "edges")]
    counts = Counter(edge["kind"] for edge in all_edges)
    block_edges = sum(bool(edge.get("to")) for edge in all_edges)
    block_count = sum(len(items(function, "blocks")) for function in functions)
    diagnostics = sorted(items(data, "diagnostics"), key=lambda item: (
        item.get("file") or "", item.get("line") or 0,
        item.get("kind") or "", item.get("message") or "",
    ))
    status = data.get("status") or ("partial" if diagnostics else "complete")
    if status not in ("complete", "partial"):
        raise ValueError(f"unknown extraction status {status!r}")
    lines = [
        "# Go 汇编基本块控制流图", "",
        f"- 模块 {code(data.get('module'))}，源码版本 {code(data.get('source_revision'))}。",
        f"- 分析器 {code(data.get('parser'))}，平台 "
        f"{code(data.get('goos', '未知系统'))}/{code(data.get('goarch'))}。",
        f"- 静态提取状态 {'完整' if status == 'complete' else '部分'}。输入文件 {len(files)} 个，诊断 {len(diagnostics)} 项。",
    ]
    if excluded := items(data, "inactive_diagnostics"):
        lines.append(f"- 未生效输入另有 {len(excluded)} 项诊断，详见 CFG JSON 的 inactive_diagnostics，不影响当前构建的提取状态。")
    if functions:
        lines.extend((
            f"- 已提取 {len(functions)} 个函数，{block_count} 个基本块，{len(all_edges)} 条边记录，"
            f"其中基本块之间 {block_edges} 条，返回 EXIT {counts['return']} 条。",
            f"- {edge_totals(counts, sum(unresolved(edge) for edge in all_edges))}。",
        ))
    lines.extend(("", "每张图仅展示对应汇编函数内的静态源码控制流，本阶段未构建或运行项目。"))
    if files:
        lines.extend(("", "输入文件"))
        digests = data.get("source_sha256") or {}
        for file in files:
            digest = f" · SHA-256 {code(digests[file])}" if file in digests else ""
            lines.append(f"- {code(file)}{digest}")
    if status == "partial":
        lines.extend(("", "部分源码或转移目标未能确认，缺口见提取诊断或函数内的未解析转移。"))
    if diagnostics:
        lines.extend(("", "## 提取诊断", "", "| 源码位置 | 类型 | 说明 |", "| --- | --- | --- |"))
        for item in diagnostics:
            position = path_line(item.get("file"), item.get("line"))
            lines.append(f"| {code(position)} | {html(item.get('kind'))} | {html(item.get('message'))} |")
    if not functions:
        detail = "当前未提取到可绘制的汇编函数，参见诊断。" if status == "partial" else "输入范围内没有可绘制的汇编函数。"
        lines.extend(("", detail))
    mixed = len(archs) > 1 or len(groups) > 1
    for arch in sorted(set(groups) | set(archs)) if mixed else sorted(groups):
        group = groups[arch]
        if mixed:
            lines.extend(("", f"## {html(arch)}"))
            if not group:
                detail = "此架构未提取到可绘制的函数，请核对输入和诊断。" if status == "partial" else "此架构输入范围内没有可绘制的函数。"
                lines.extend(("", detail))
        for function in group:
            render_function(lines, function, block_limit, 3 if mixed else 2)
    return "\n".join(lines).rstrip() + "\n"


def main():
    """命令行入口：读取 CFG JSON 并写出分图后的 Markdown 文件。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="assembly CFG JSON")
    parser.add_argument("output", type=Path, help="destination Markdown file")
    parser.add_argument("--max-blocks", type=int, default=DEFAULT_BLOCKS_PER_DIAGRAM,
                        help="maximum number of basic blocks per diagram")
    args = parser.parse_args()
    if args.max_blocks < 1:
        parser.error("--max-blocks must be positive")
    try:
        data = json.loads(args.input.read_text(encoding="utf-8"))
        args.output.write_text(render(data, args.max_blocks), encoding="utf-8")
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()
