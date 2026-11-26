"""Shared helpers for the go-kunpeng-migration external test harness.

Policies encoded here (user directives):
- RECORD-ONLY: tests never modify the skill tree; the read-only sentinel
  (tree_digest) proves it per run. Findings go to reports/, never to the skill.
- Information boundary: hardware info and project layout info are usable;
  secrets/credentials are out of scope and must never be recorded.
"""
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent


def skill_root() -> Path:
    """Resolve the skill tree from the candidate layouts."""
    here = HERE
    for cand in (
        here.parent.parent / "source-migration" / "go-kunpeng-migration",  # repo layout
        here.parent / "go-kunpeng-migration",                              # flat mirror
        here.parent.parent / "go-kunpeng-migration",                       # nested mirror
    ):
        if (cand / "scripts" / "plan9_recipe_gen.py").exists():
            return cand
    return here.parent.parent / "source-migration" / "go-kunpeng-migration"


def skill_scripts() -> Path:
    return skill_root() / "scripts"


def skill_assets() -> Path:
    return skill_root() / "assets" / "plan9-arm64"


def test_version() -> str:
    return time.strftime("%Y%m%d") + "-1"


def tree_digest(root: Path, exclude=("__pycache__", ".ruff_cache", ".git")) -> str:
    """Deterministic digest of a whole tree (read-only sentinel)."""
    sha = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if any(part in exclude for part in p.parts):
            continue
        if p.is_file():
            sha.update(str(p.relative_to(root)).encode())
            sha.update(hashlib.sha256(p.read_bytes()).digest())
    return sha.hexdigest()


def run(argv, timeout=900, env=None, cwd=None):
    """Run a subprocess, returning (rc, stdout, stderr)."""
    r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                       env=env, cwd=cwd)
    return r.returncode, r.stdout, r.stderr


def py(argv, timeout=900, cwd=None):
    """Run a python script from the skill's scripts dir with -B."""
    return run([sys.executable, "-B", *argv], timeout=timeout, cwd=cwd)


def go_env():
    """Discover go + GOROOT include for arm64 assembly probes."""
    import shutil
    go = shutil.which("go")
    if not go:
        return None, None
    rc, out, _ = run([go, "env", "GOROOT"], timeout=60)
    return (go, out.strip() + "/pkg/include") if rc == 0 else (go, None)


def arm64_asm_probe(go, goroot_inc, asm_file):
    """go tool asm under GOOS=linux GOARCH=arm64; True/False/None."""
    import os
    if not go or not goroot_inc:
        return None
    env = dict(os.environ, GOOS="linux", GOARCH="arm64")
    rc, _, _ = run([go, "tool", "asm", "-I", goroot_inc, "-p", "selftest",
                    "-o", os.devnull, str(asm_file)], timeout=120, env=env)
    return rc == 0


class Report:
    """Structured, versioned run report — the record-only ledger."""

    def __init__(self, version):
        self.doc = {
            "schema_version": 1,
            "test_version": version,
            "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "env": {},
            "stages": [],
            "problems": [],
        }

    def env_fingerprint(self, extra=None):
        import platform
        self.doc["env"].update({
            "python": platform.python_version(),
            "machine": platform.machine(),
            "node": platform.node(),
        })
        if extra:
            self.doc["env"].update(extra)

    def stage(self, name, items):
        counts = {}
        for it in items:
            counts[it["status"]] = counts.get(it["status"], 0) + 1
        self.doc["stages"].append({"name": name, "items": items, "counts": counts})
        return counts

    def problem(self, item_id, detail, kind="failure"):
        self.doc["problems"].append({"id": item_id, "kind": kind, "detail": detail,
                                     "first_seen": self.doc["test_version"]})

    def write(self, reports_dir):
        reports_dir.mkdir(parents=True, exist_ok=True)
        self.doc["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        v = self.doc["test_version"]
        (reports_dir / f"run-{v}.json").write_text(
            json.dumps(self.doc, ensure_ascii=False, indent=1), encoding="utf-8")
        lines = [f"# 自测运行 {v}", "",
                 f"开始 {self.doc['started']} · 结束 {self.doc['finished']}", ""]
        for s in self.doc["stages"]:
            c = s["counts"]
            lines.append(f"## {s['name']} — " +
                         " ".join(f"{k}:{v2}" for k, v2 in sorted(c.items())))
            for it in s["items"]:
                if it["status"] != "pass":
                    lines.append(f"- [{it['status']}] {it['id']} — {it.get('detail', '')[:160]}")
            lines.append("")
        if self.doc["problems"]:
            lines.append("## 问题台账（只记录，不修改 skill）")
            for pr in self.doc["problems"]:
                lines.append(f"- {pr['id']} ({pr['kind']}): {pr['detail'][:200]}")
        (reports_dir / f"run-{v}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return reports_dir / f"run-{v}.json"
