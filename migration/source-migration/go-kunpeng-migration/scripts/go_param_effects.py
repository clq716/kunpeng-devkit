#!/usr/bin/env python3
"""扫描 Go 函数体，找出经指针、切片或数组参数发生的写入与外传。

供纯 Go 参考的一致性准入使用：汇编入口写回的参数要与 Go 参考写回的参数按位置对得上，
参考才能充当规格与差分对照。只按 Go 的语法机制切分语句和赋值，不理解类型系统：
`len`、`cap` 视为只读，`copy`、`clear` 写第一个参数，`append` 与其他调用把实参记为外传
（被调方可能写入）。纯标准库，Python 3.9+。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

Token = Tuple[str, str, int]

_OPS = (
    ":=", "==", "!=", "<=", ">=", "&&", "||", "<<=", ">>=", "&^=", "...", "++", "--", "<<", ">>", "&^", "<-",
    "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=",
)
# 自动分号插入：名字、字面量与这些记号后换行即语句结束；其余关键字不会。
_KEYWORDS_TERMINATING = frozenset({"break", "continue", "fallthrough", "return"})
_KEYWORDS = _KEYWORDS_TERMINATING | frozenset({
    "if", "else", "for", "range", "switch", "case", "default", "defer", "go", "select", "func", "var", "const", "type",
})
_ASSIGNMENT_OPS = frozenset({"=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=", "&^="})
_OPENING, _CLOSING = ("(", "[", "{"), (")", "]", "}")
# 别名右值里允许出现的运算符：取址、索引、切片、选择子与下标算术。
_ALIAS_OPS = frozenset({".", "[", "]", "&", ":", "+", "-"})


def tokenize(source: str) -> List[Token]:
    """把 Go 源码切成带行号的记号，丢弃注释与空白；字符串与字符字面量各记为一个记号。"""
    tokens: List[Token] = []
    i, line, size = 0, 1, len(source)
    while i < size:
        ch = source[i]
        if ch == "\n":
            line += 1
            i += 1
        elif ch.isspace():
            i += 1
        elif source.startswith("//", i):
            end = source.find("\n", i)
            i = size if end < 0 else end
        elif source.startswith("/*", i):
            end = source.find("*/", i + 2)
            end = size if end < 0 else end + 2
            line += source.count("\n", i, end)
            i = end
        elif ch in "\"`'":
            end = i + 1
            while end < size and source[end] != ch and not (ch != "`" and source[end] == "\n"):
                end += 2 if ch != "`" and source[end] == "\\" else 1
            end = min(end + 1, size)
            tokens.append(("literal", source[i:end], line))
            line += source.count("\n", i, end)
            i = end
        elif ch.isalpha() or ch == "_":
            end = i + 1
            while end < size and (source[end].isalnum() or source[end] == "_"):
                end += 1
            tokens.append(("name", source[i:end], line))
            i = end
        elif ch.isdigit():
            end = i + 1
            while end < size and (source[end].isalnum() or source[end] in "._"):
                end += 1
            tokens.append(("number", source[i:end], line))
            i = end
        else:
            for op in _OPS:
                if source.startswith(op, i):
                    tokens.append(("op", op, line))
                    i += len(op)
                    break
            else:
                tokens.append(("op", ch, line))
                i += 1
    return tokens


def _ends_statement(token: Token) -> bool:
    kind, text, _ = token
    return (kind in ("number", "literal")
            or kind == "name" and (text not in _KEYWORDS or text in _KEYWORDS_TERMINATING)
            or kind == "op" and text in (")", "]", "}", "++", "--"))


def statements(tokens: List[Token]) -> List[List[Token]]:
    """按自动分号规则切出语句：花括号、顶层分号与括号外的有效换行都是语句边界。"""
    result: List[List[Token]] = []
    current: List[Token] = []
    depth, last_line = 0, 0

    def flush() -> None:
        nonlocal current
        if current:
            result.append(current)
            current = []

    for token in tokens:
        kind, text, line = token
        if current and line > last_line and depth == 0 and _ends_statement(current[-1]):
            flush()
        if kind == "op" and text in ("{", "}"):
            flush()
            last_line = line
            continue
        if kind == "op" and text == ";" and depth == 0:
            flush()
            last_line = line
            continue
        current.append(token)
        if kind == "op":
            if text in ("(", "["):
                depth += 1
            elif text in (")", "]"):
                depth = max(depth - 1, 0)
        last_line = line
    flush()
    return result


def _matching(tokens: List[Token], opening: int) -> int:
    """返回与 `opening` 处左括号配对的右括号下标；不闭合时取语句末尾。"""
    depth = 0
    for index in range(opening, len(tokens)):
        kind, text, _ = tokens[index]
        if kind == "op" and text in _OPENING:
            depth += 1
        elif kind == "op" and text in _CLOSING:
            depth -= 1
            if depth == 0:
                return index
    return len(tokens)


def _split_top_level(tokens: List[Token], separator: str) -> List[List[Token]]:
    """按顶层分隔记号切分；嵌套括号整体落在一段里。"""
    parts, part, depth = [], [], 0
    for token in tokens:
        kind, text, _ = token
        if kind == "op":
            if text in _OPENING:
                depth += 1
            elif text in _CLOSING:
                depth -= 1
            elif text == separator and depth == 0:
                parts.append(part)
                part = []
                continue
        part.append(token)
    parts.append(part)
    return parts


_CONSTANT_NAMES = frozenset({"true", "false", "nil"})


def is_placeholder(body: str, has_params: bool) -> bool:
    """函数体是否只是占位：没有语句、只有 panic，或带参数却只返回常量。这样的函数没有实现入口的算法。"""
    listed = statements(tokenize(body))
    for statement in listed:
        kind, text, _ = statement[0]
        if kind != "name":
            return False
        if text == "panic" and len(statement) > 1 and statement[1][1] == "(":
            continue
        constant = all(item[0] in ("number", "literal") or item[0] == "name" and item[1] in _CONSTANT_NAMES
                       or item[0] == "op" and item[1] in ("-", ",") for item in statement[1:])
        if text != "return" or not constant or not has_params:
            return False
    return True


def scan(signature: str, source: str, parse_signature) -> Dict[str, Any]:
    """返回签名的参数名，以及函数体里经指针、切片或数组参数发生的写入、外传、重绑定与调用的本包函数名。

    写入与外传按参数下标给出，两侧参数名可以不同。`parse_signature` 须接受 `(签名, with_names=True)`
    并给出 `names.params` 与 `params`。签名解析不出或没有源码时 `resolved` 为 False，调用方按证据不足处理。
    `placeholder` 标出只有空函数体、panic 或常量返回的占位函数。
    """
    parsed = parse_signature(signature, with_names=True) if signature else None
    if not parsed or not source:
        return {"resolved": False, "names": [], "writes": [], "may_write": [], "rebound": [], "calls": [], "placeholder": False}
    index_of = {
        name: index for index, (name, kind) in enumerate(zip(parsed["names"]["params"], parsed["params"]))
        if name and kind.startswith(("*", "["))
    }
    body = source[source.find("{") + 1:] if "{" in source else source
    writes: Set[int] = set()
    may_write: Set[int] = set()
    rebound: Set[int] = set()
    calls: Set[str] = set()
    aliases: Dict[str, int] = {}

    def parameter(text: str) -> Optional[int]:
        return index_of.get(text, aliases.get(text))

    def roots(tokens: List[Token]) -> Set[int]:
        """表达式里出现的间接参数；局部别名追溯到它指向的参数。"""
        return {index for index in (parameter(text) for kind, text, _ in tokens if kind == "name") if index is not None}

    def alias_target(tokens: List[Token]) -> Optional[int]:
        """右值是否只是某个间接参数本身、取址、索引或切片；是则返回它的下标，表示新局部变量是它的别名。"""
        found: Set[int] = set()
        for kind, text, _ in tokens:
            index = parameter(text) if kind == "name" else None
            if index is not None:
                found.add(index)
            elif kind == "literal" or kind == "op" and text not in _ALIAS_OPS:
                return None
        return found.pop() if len(found) == 1 else None

    def rebind(name: str, value: Optional[List[Token]]) -> None:
        """给变量本身重新赋值：右值仍是它自己的切片或取址时继续追踪，换成别的值后不再追踪。

        参数被换成别的值后无法再判断写入落在哪里，记入重绑定；局部变量按右值是否仍是参数的切片或取址更新别名。
        """
        alias = alias_target(value) if value is not None else None
        if name in index_of:
            if alias != index_of[name]:
                rebound.add(index_of[name])
            return
        if alias is None:
            aliases.pop(name, None)
        else:
            aliases[name] = alias

    for statement in statements(tokenize(body)):
        start = 0
        for index, (kind, text, _) in enumerate(statement):
            if kind != "op":
                continue
            if text == "(":
                # 名字或选择子后紧跟左括号是调用或类型转换；关键字后的括号是控制流头部。
                before = statement[index - 1] if index else None
                if before and before[0] == "name" and before[1] not in _KEYWORDS:
                    # 选择子后面的名字是方法或别的包的函数，只有裸名字才是对本包函数的调用。
                    qualifier = statement[index - 2] if index > 1 else None
                    if not (qualifier and qualifier[0] == "op" and qualifier[1] == "."):
                        calls.add(before[1])
                    close = _matching(statement, index)
                    for position, argument in enumerate(_split_top_level(statement[index + 1:close], ",")):
                        argument_roots = roots(argument)
                        if not argument_roots:
                            continue
                        if before[1] in ("copy", "clear", "append") and position == 0:
                            (may_write if before[1] == "append" else writes).update(argument_roots)
                        elif before[1] not in ("len", "cap", "make", "new"):
                            may_write.update(argument_roots)
            elif text in ("++", "--"):
                writes.update(roots(statement[start:index]))
                start = index + 1
            elif text in _ASSIGNMENT_OPS or text == ":=":
                left, right = statement[start:index], statement[index + 1:]
                values = _split_top_level(right, ",")
                if text == ":=":
                    # for、if、switch 头部的 := 声明语句作用域的新变量：与参数同名只是遮蔽，循环或分支结束后参数仍是参数。
                    # range 声明的下标与元素是新的局部值，不是被遍历表达式的别名。
                    scoped = bool(statement) and statement[0][1] in ("for", "if", "switch")
                    ranging = any(token[0] == "name" and token[1] == "range" for token in right)
                    for name in [token[1] for token in left if token[0] == "name" and token[1] not in _KEYWORDS]:
                        if not (scoped and name in index_of):
                            rebind(name, None if ranging else (values[0] if len(values) == 1 else None))
                else:
                    # `=` 的左值与右值按位置配对。裸名字是变量本身的赋值，不是经它写入：普通赋值按右值是否仍是
                    # 参数的切片或取址更新别名；复合赋值得到的是数值，不再是任何参数的别名。
                    targets = _split_top_level(left, ",")
                    for position, target in enumerate(targets):
                        if len(target) == 1 and target[0][0] == "name":
                            paired = values[position] if len(values) == len(targets) else None
                            rebind(target[0][1], paired if text == "=" else None)
                        else:
                            writes.update(roots(target))
                start = len(statement)
    return {
        "resolved": True,
        "names": list(parsed["names"]["params"]),
        "writes": sorted(writes - rebound),
        "may_write": sorted(may_write - writes - rebound),
        "rebound": sorted(rebound),
        "calls": sorted(calls),
        "placeholder": "{" in source and is_placeholder(body, bool(parsed["params"])),
    }


def compare(
    reference: Dict[str, Any], assembly: Iterable[int], assembly_names: List[str], *, unattributed: int = 0, truncated: bool = False,
) -> Dict[str, Any]:
    """按参数位置比对 Go 参考与汇编入口经参数发生的写入。

    `assembly` 是静态分析认定入口写回的参数下标，`assembly_names` 给出入口的参数名供报告使用，
    `unattributed` 是无法归属到参数的写回条数。`match` 表示两侧写入的参数位置一致，
    `mismatch` 表示有一侧写了另一侧不写的参数，`unknown` 表示证据不足：源码不完整、
    写回无法归属或参数被重绑定。
    """
    if not reference.get("resolved"):
        return {"verdict": "unknown", "reason": "reference source or signature unavailable"}
    writes, may, rebound = set(reference["writes"]), set(reference["may_write"]), set(reference["rebound"])
    names, assembly_names = reference["names"], list(assembly_names)
    shown = lambda group, labels: ", ".join(f"parameter {i + 1} (`{labels[i]}`)" for i in sorted(group))
    if unattributed:
        return {"verdict": "unknown", "reason": f"{unattributed} assembly write(s) not attributed to a parameter"}
    if rebound:
        return {"verdict": "unknown", "reason": f"reference rebinds {shown(rebound, names)}"}
    only_assembly = assembly - writes - may
    if only_assembly:
        if truncated:
            return {"verdict": "unknown", "reason": "reference source is truncated; a write may be hidden"}
        return {"verdict": "mismatch", "reason": f"assembly writes {shown(only_assembly, assembly_names)}; the reference does not"}
    if writes - assembly:
        return {"verdict": "mismatch", "reason": f"reference writes {shown(writes - assembly, names)}; the assembly does not"}
    return {
        "verdict": "match", "reason": "",
        "assembly_writes": sorted(assembly), "reference_writes": sorted(writes),
        "reference_may_write": sorted(may - assembly),
    }
