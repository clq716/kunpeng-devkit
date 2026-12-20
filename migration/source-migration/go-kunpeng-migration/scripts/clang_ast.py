"""共享 Clang JSON AST 读取与校验。通过管道边运行边按顶层声明解析，不落盘整份 AST。"""

from __future__ import annotations

import codecs
from concurrent.futures import ThreadPoolExecutor, TimeoutError as WorkerTimeout
from contextlib import contextmanager
import json
import os
import signal
import subprocess
from threading import Event
from time import monotonic
from typing import Any, Callable, Dict, Iterator, List, Optional

_AST_CHUNK_MIN = 1 << 17
_AST_CHUNK_MAX = 1 << 26
_AST_DIAG_HEAD_BYTES = 8192
_SYSTEM_RUN = subprocess.run


class AstCaptureError(OSError):
    """AST 管道创建失败；与子进程自身的 OSError 区分，供调用方分别定性。"""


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


class AstCommandError(ValueError):
    """Clang 返回非零状态，保留编译器的诊断。"""


def _run_posix(cmd, writer, timeout, drained, pool):
    """编译包装器可能先于子进程退出。两路管道读完前不回收组长，避免复用组号。"""
    with subprocess.Popen(cmd, stdout=writer, stderr=subprocess.PIPE, text=True, start_new_session=True) as proc:
        writer.close()
        deadline = monotonic() + timeout
        try:
            errors = pool.submit(proc.stderr.read)
            if not drained.wait(timeout):
                raise subprocess.TimeoutExpired(cmd, timeout)
            stderr = errors.result(timeout=max(0, deadline - monotonic()))
            code = proc.wait(timeout=max(0, deadline - monotonic()))
        except (subprocess.TimeoutExpired, WorkerTimeout) as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise subprocess.TimeoutExpired(cmd, timeout) from exc
        return subprocess.CompletedProcess(cmd, code, None, stderr)


@contextmanager
def captured_ast_dump(cmd: List[str], run_fn: Callable[..., Any], timeout: int) -> Iterator[ClangAstItemStream]:
    """生产者与读取方并行。POSIX 下自建编译进程组，其他平台和外部运行器沿用原超时。

    读者解析失败时仍排空剩余字节，避免生产者卡在写端。退出前必须核对返回码，
    即使收到完整 JSON 也不能接受失败的编译。编译失败时优先返回原始诊断。
    """
    try:
        read_fd, write_fd = os.pipe()
    except OSError as exc:
        raise AstCaptureError(*exc.args) from exc
    with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb") as writer:
        drained = Event()

        def produce():
            with writer:
                if os.name == "posix" and run_fn is _SYSTEM_RUN:
                    return _run_posix(cmd, writer, timeout, drained, pool)
                return run_fn(cmd, stdout=writer, stderr=subprocess.PIPE, text=True, timeout=timeout)

        with ThreadPoolExecutor(max_workers=2) as pool:
            job = pool.submit(produce)
            head = b""
            try:
                # peek 不移动读指针。支持直接返回 stdout 的等价运行器。
                head = reader.peek(1)[:_AST_DIAG_HEAD_BYTES]
                if not head:
                    drained.set()
                payload = reader if head else (job.result().stdout or b"")
                declarations = iter(ClangAstItemStream(payload))
                yield declarations
                for _ in declarations:
                    pass
            finally:
                try:
                    while reader.read(_AST_CHUNK_MIN):
                        pass
                finally:
                    drained.set()
                proc = job.result()
                if proc.returncode:
                    hint = proc.stderr or proc.stdout or head
                    if isinstance(hint, bytes):
                        hint = hint.decode("utf-8", "replace")
                    raise AstCommandError(hint or f"Clang exited with status {proc.returncode}")
