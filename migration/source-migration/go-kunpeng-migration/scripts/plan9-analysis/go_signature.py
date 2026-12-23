"""对 Go 声明和汇编宿主签名进行语法比较。"""

import re
from typing import Any, Dict, List, Optional, Tuple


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

    def list(self, closer: str, names: Optional[List[str]] = None) -> str:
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
        if names is not None:
            names.extend(item[0] if named else "" for item in items)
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


def is_identifier(token: Optional[str]) -> bool:
    """判断记号是否为可作函数名的标识符；类型关键字不算。"""
    return token is not None and token not in _NAME_KEYWORDS and bool(re.fullmatch(r"[A-Za-z_]\w*", token))


def parse_go_signature(text: Any, *, with_names: bool = False) -> Optional[Dict[str, Any]]:
    """解析 Go 签名的类型序列。可选保留顶层槽声明名，匿名槽用空串标识。"""
    if not isinstance(text, str) or not text.strip().startswith("func"):
        return None
    try:
        reader = _TypeReader(text)
        reader.take("func")
        name, params, group = "", [], ""
        param_names, result_names = ([], []) if with_names else (None, None)
        if reader.peek() == "(":
            reader.take()
            group = reader.list(")", param_names)
            # 第一个括号组之后紧跟"标识符 + 左括号"时它是接收者；否则它就是省略函数名签名的参数表。
            if is_identifier(reader.peek()) and reader.peek_at(1) == "(":
                name = reader.take()
                reader.take("(")
                param_names = [] if with_names else None
                params = reader.list(")", param_names)
            else:
                params = group
        elif is_identifier(reader.peek()):
            name = reader.take()
            if reader.peek() != "(":
                return None
            reader.take("(")
            params = reader.list(")", param_names)
        results = ""
        if reader.peek() == "(":
            reader.take()
            results = reader.list(")", result_names)
        elif reader.peek() is not None:
            results = reader.type(variadic=False)
            if with_names:
                result_names = [""]
        if reader.peek() not in (None, ";"):
            return None
        split = lambda types: types.split(",") if types else []
        signature = {"name": name, "params": split(params), "results": split(results)}
        if with_names:
            signature["names"] = {"params": param_names, "results": result_names}
        return signature
    except _SignatureError:
        return None


def blank_identifier_count(signature: str) -> int:
    """在已解析的 Go 签名中，只统计独立的空白标识符，排除带下划线的普通名称。"""
    return _TypeReader(signature).tokens.count("_")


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
