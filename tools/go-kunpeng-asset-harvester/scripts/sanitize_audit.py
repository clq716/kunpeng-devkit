#!/usr/bin/env python3
"""Static sanitization and de-specialization audit for staging asset payloads.

Ensures no open-source repo names, private struct offsets, non-freestanding
libc headers, host absolute paths, or doc-style violations enter plan9-arm64.
Python 3.9+ stdlib only.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Optional, Set

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import batch_queue  # noqa: E402
import target_bridge  # noqa: E402

STATIC_BANNED_TOKENS = {
    "klauspost",
    "cespare",
    "bytedance",
    "minio",
    "pierrec",
    "golang/snappy",
    "simdjson",
}

ALLOWED_SYSTEM_INCLUDES = {
    "stdint.h",
    "stddef.h",
    "stdbool.h",
    "arm_neon.h",
    "arm_sve.h",
    "arm_acle.h",
}

FORBIDDEN_CODE_PATTERNS = [
    ("forbidden_url", re.compile(r"https?://(?:github|gitlab|gitee|gitcode)\.com/", re.IGNORECASE)),
    ("forbidden_host_path", re.compile(r"(?:/home/[a-zA-Z0-9._-]+/|/Users/[a-zA-Z0-9._-]+/|C:\\\\Users\\\\)")),
    ("forbidden_struct_offset", re.compile(r"\boffsetof\s*\(|struct_offset\s*=")),
    ("forbidden_libc_call", re.compile(r"\b(?:printf|fprintf|malloc|calloc|realloc|free|exit|abort)\s*\(")),
    ("forbidden_git_trailer", re.compile(r"(?:Signed-off-by|Co-authored-by|Reviewed-by|Change-Id)\s*:", re.IGNORECASE)),
    ("forbidden_pr_or_commit_ref", re.compile(r"\b(?:PR\s*#\d+|pull/\d+|commit\s+[0-9a-f]{12,40})\b", re.IGNORECASE)),
]

BANNED_DOC_PHRASES = (
    "闭环",
    "硬闸门",
    "重门禁",
    "定轨",
    "建账",
    "销账",
    "打通绿基线",
    "健康体检",
    "深挖",
    "开放世界",
    "底座",
    "蓝图",
    "发力点",
    "避坑",
    "利器",
    "正交分层",
    "彻底免疫",
    "挤爆",
    "暴跌",
    "抓手",
    "全链路",
    "——",
    " — ",
)

INCLUDE_RE = re.compile(r'^\s*#\s*include\s*([<"])([^>"]+)[>"]', re.MULTILINE)


def _extract_dynamic_banned_tokens(
    staging_dir: Path,
    work_dir: Optional[Path] = None,
    extra_tokens: Optional[List[str]] = None,
) -> Set[str]:
    tokens: Set[str] = set(STATIC_BANNED_TOKENS)
    for tok in extra_tokens or []:
        t = tok.strip().lower()
        if len(t) >= 4:
            tokens.add(t)

    def _add_repo_identifiers(name: str, go_module: str) -> None:
        if name:
            cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "", name).lower()
            if len(cleaned) >= 5 and cleaned not in ("bytes", "crypto", "compress", "numeric", "codec", "hash"):
                tokens.add(cleaned)
        if go_module:
            parts = [p.lower() for p in re.split(r"[/.]", go_module) if p]
            for p in parts:
                if p in ("github", "com", "org", "io", "dev", "net", "golang", "go", "pkg", "internal", "src", "v2", "v3"):
                    continue
                if len(p) >= 5 and p not in ("bytes", "crypto", "compress", "numeric", "codec", "hash", "xxhash", "crc32"):
                    tokens.add(p)

    manifest_file = staging_dir / "manifest.json"
    if manifest_file.is_file():
        try:
            mdoc = json.loads(manifest_file.read_text(encoding="utf-8"))
            for src in mdoc.get("source_projects") or []:
                if isinstance(src, dict):
                    _add_repo_identifiers(str(src.get("name", "")), str(src.get("go_module", "")))
                elif isinstance(src, str):
                    _add_repo_identifiers(src, "")
        except Exception:
            pass

    if work_dir and (work_dir / "batch_manifest.json").is_file():
        try:
            bm = batch_queue.load_manifest(work_dir)
            for r in bm.get("repos") or []:
                _add_repo_identifiers(str(r.get("name", "")), str(r.get("go_module", "")))
        except Exception:
            pass

    return tokens


def audit_payload(
    staging_dir: Path,
    work_dir: Optional[Path] = None,
    extra_banned: Optional[List[str]] = None,
) -> Dict[str, Any]:
    staging_dir = staging_dir.resolve()
    payload_dir = staging_dir / "payload"
    if not payload_dir.is_dir():
        return {
            "ok": False,
            "errors": [f"Missing payload directory: {payload_dir}"],
            "checked_files": 0,
        }

    banned_tokens = _extract_dynamic_banned_tokens(staging_dir, work_dir=work_dir, extra_tokens=extra_banned)
    errors: List[str] = []
    warnings: List[str] = []
    checked = 0

    for fp in sorted(p for p in payload_dir.rglob("*") if p.is_file()):
        rel = fp.relative_to(payload_dir).as_posix()
        checked += 1
        try:
            text = fp.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            errors.append(f"{rel}: non-UTF-8 binary content is not allowed in asset payload")
            continue

        low = text.lower()
        for tok in sorted(banned_tokens):
            if re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", low):
                errors.append(f"{rel}: contains banned project/repo token '{tok}'")

        for label, pat in FORBIDDEN_CODE_PATTERNS:
            if pat.search(text):
                errors.append(f"{rel}: matched forbidden pattern ({label})")

        if fp.suffix in (".c", ".h"):
            for m in INCLUDE_RE.finditer(text):
                delim, header = m.group(1), m.group(2).strip()
                if delim == "<":
                    if header not in ALLOWED_SYSTEM_INCLUDES:
                        errors.append(
                            f"{rel}: non-freestanding system header <{header}> is forbidden"
                        )
                else:
                    if header.startswith("/") or ".." in header:
                        errors.append(f"{rel}: unsafe relative/absolute include \"{header}\"")

        if fp.suffix == ".md":
            lines = text.splitlines()
            if len(lines) > 100:
                errors.append(f"{rel}: markdown playbook exceeds 100 lines ({len(lines)})")
            if len(text.encode("utf-8")) > 6144:
                errors.append(f"{rel}: markdown playbook exceeds 6 KB ({len(text.encode('utf-8'))} B)")
            for phrase in BANNED_DOC_PHRASES:
                if phrase == " — ":
                    prose_only = "\n".join(
                        ln for ln in lines if not ln.lstrip().startswith("|")
                    )
                    if phrase in prose_only:
                        errors.append(f"{rel}: contains forbidden doc phrase '{phrase}'")
                elif phrase in text:
                    errors.append(f"{rel}: contains forbidden doc phrase '{phrase}'")

        if fp.suffix == ".json":
            try:
                jdoc = json.loads(text)
            except ValueError as exc:
                errors.append(f"{rel}: invalid JSON ({exc})")
                continue
            if rel.startswith("operators/") and isinstance(jdoc, dict):
                go_sig = str(jdoc.get("go_sig") or "")
                if re.search(r"\*[A-Z][A-Za-z0-9_]*", go_sig):
                    errors.append(
                        f"{rel}: operator go_sig contains concrete struct pointer '{go_sig}'; use primitive/slice args or move to skeleton"
                    )

    if checked == 0:
        errors.append("payload directory contains zero files")

    return {
        "ok": len(errors) == 0,
        "checked_files": checked,
        "banned_token_count": len(banned_tokens),
        "errors": errors,
        "warnings": warnings,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit a staging asset bundle for sanitization and purity.")
    parser.add_argument("--staging-dir", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, help="Optional work dir to load dynamic repo blacklist")
    parser.add_argument("--ban-token", action="append", default=[], help="Additional banned token (repeatable)")
    args = parser.parse_args()

    res = audit_payload(args.staging_dir, work_dir=args.work_dir, extra_banned=args.ban_token)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
