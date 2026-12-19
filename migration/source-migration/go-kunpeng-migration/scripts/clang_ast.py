"""Clang JSON AST 探测的内部共享库（纯标准库，无命令行入口，Python 3.9+）。

供同目录的 C/汇编构建脚本复用同一份低内存实现：`-ast-dump=json` 输出写入
受控 TMPDIR 临时文件（captured_ast_dump），clang 失败且 stderr 为空时读临时
文件头部作诊断（failure_hint），再由 ClangAstItemStream 按顶层声明逐项
raw_decode 消费并校验到 EOF。各调用方保留自己的命令参数、超时、子进程入口
与错误处理。
"""

from __future__ import annotations

import codecs
from contextlib import contextmanager
import json
import subprocess
import tempfile
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

_AST_CHUNK_MIN = 1 << 17
_AST_CHUNK_MAX = 1 << 26
_AST_DIAG_HEAD_BYTES = 8192


class AstCaptureError(OSError):
    """AST 受控临时文件创建失败；与子进程自身的 OSError 区分，供调用方分别定性。"""


class ClangAstItemStream:
    """增量解析 Clang JSON AST 顶层 inner 数组，逐项产出顶层声明对象。

    节点边界只由 json.JSONDecoder.raw_decode 判定，不按缩进或正则猜测；支持
    任意空白、字符串转义、内嵌同名键与单个超大声明。常规读取用固定小块，仅
    单项未随缓冲读满时倍增续读，不用异常位置猜测截断；已消费文本及时回收，
    峰值占用约为最大单个声明。消费方即使提前停止访问节点，仍会继续 next()
    到 EOF，尾部结构校验不会被跳过。
    """

    _WS = " \t\n\r"

    def __init__(self, payload: Any) -> None:
        self._src = payload
        self._off = 0
        self._mode = ("str" if isinstance(payload, str)
                      else "bytes" if isinstance(payload, bytes) else "file")
        self._utf8 = None if self._mode == "str" else codecs.getincrementaldecoder("utf-8")()
        self._dec = json.JSONDecoder()
        self._buf = ""
        self._pos = 0
        self._eof = False
        self._want = _AST_CHUNK_MIN


    def _load(self) -> bool:
        """只在补读时回收已消费的前缀，避免反复复制长文本。"""
        if self._pos:
            self._buf = self._buf[self._pos:]
            self._pos = 0
        if self._eof:
            return False
        if self._mode == "file":
            chunk = self._src.read(self._want)
        else:
            chunk = self._src[self._off:self._off + self._want]
            self._off += len(chunk)
        if not chunk:
            self._eof = True
            if self._utf8 is not None:
                self._buf += self._utf8.decode(b"", True)
            return False
        self._buf += self._utf8.decode(chunk) if self._utf8 is not None else chunk
        return True

    def _take(self) -> Optional[str]:
        """消费并返回下一个非空白字符；EOF 返回 None。"""
        while True:
            while self._pos < len(self._buf) and self._buf[self._pos] in self._WS:
                self._pos += 1
            if self._pos < len(self._buf):
                c = self._buf[self._pos]
                self._pos += 1
                return c
            if not self._load():
                return None

    def _value(self) -> Any:
        """从当前位置 raw_decode 一个完整 JSON 值。

        数字顶到缓冲末端且未到 EOF 时续读重判；解码失败不按异常位置猜测
        截断：未到 EOF 倍增续读重试，EOF 直接抛出，跨块的长字符串、转义
        与数值不会被误报，截断输入不会被接受。
        """
        if self._take() is None:
            raise ValueError("missing JSON value")
        self._pos -= 1
        while True:
            try:
                obj, end = self._dec.raw_decode(self._buf, self._pos)
            except ValueError:
                if self._eof:
                    raise
                self._want = min(self._want * 2, _AST_CHUNK_MAX)
                if not self._load():
                    raise
                continue
            # 数值可在小数点或指数处被截成一个较短但合法的前缀。
            if type(obj) in (int, float) and not self._eof:
                if end == len(self._buf) or self._buf[end] in ".Ee":
                    self._load()
                    continue
            self._pos = end
            self._want = _AST_CHUNK_MIN
            return obj

    def _members(self, opening: str, closing: str) -> Iterator[None]:
        """按 JSON 的逗号规则消费一层数组或对象，由调用者读取各成员。"""
        if self._take() != opening:
            raise ValueError(f"expected {opening!r}")
        c = self._take()
        if c == closing:
            return
        while c is not None and c != closing:
            self._pos -= 1
            yield
            c = self._take()
            if c == closing:
                return
            if c != ",":
                raise ValueError(f"expected ',' or {closing!r}")
            c = self._take()
        raise ValueError("missing member")

    def __iter__(self) -> Iterator[Dict[str, Any]]:
        seen_inner = False
        for _ in self._members("{", "}"):
            key = self._value()
            if not isinstance(key, str) or self._take() != ":":
                raise ValueError("invalid object member")
            if key != "inner":
                self._value()
                continue
            if seen_inner:
                raise ValueError("duplicate inner array")
            seen_inner = True
            for _ in self._members("[", "]"):
                node = self._value()
                if not isinstance(node, dict):
                    raise ValueError("expected AST declaration")
                yield node
        if self._take() is not None:
            raise ValueError("unexpected trailing data")


@contextmanager
def captured_ast_dump(
    cmd: List[str], run_fn: Callable[..., Any], timeout: int,
) -> Iterator[Tuple[Any, Any]]:
    """在受控 TMPDIR 临时文件里运行 clang `-ast-dump=json` 探测命令。

    stdout 一律写进临时文件，不落源码目录，也不让整份 JSON 与解析结果同时
    驻留；临时文件创建失败抛 AstCaptureError，run_fn 自身的 OSError 原样
    上抛，由调用方分别定性。产出 `(proc, payload)`：子进程被替换（测试
    mock）时按 PIPE 习惯退回返回的 stdout 负载，解析路径不变；否则 payload
    即临时文件本体（已回卷到 0）。clang 失败且 stderr 为空时用 failure_hint
    读临时文件头部作诊断。
    """
    try:
        ast_fp = tempfile.TemporaryFile()
    except OSError as exc:
        raise AstCaptureError(*exc.args) from exc
    with ast_fp:
        proc = run_fn(cmd, stdout=ast_fp, stderr=subprocess.PIPE, text=True, timeout=timeout)
        payload = proc.stdout
        if payload is None:
            ast_fp.seek(0)
            payload = ast_fp
        yield proc, payload


def failure_hint(ast_fp: Any) -> str:
    """clang 失败且 stderr 为空时，读 AST 临时文件头部几 KB 作为诊断文本。"""
    try:
        ast_fp.seek(0)
        raw_head = ast_fp.read(_AST_DIAG_HEAD_BYTES)
    except OSError:
        return ""
    hint = raw_head.decode("utf-8", "replace")
    if len(raw_head) >= _AST_DIAG_HEAD_BYTES:
        hint += "\n...[truncated]"
    return hint
