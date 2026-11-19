#!/usr/bin/env python3
"""Prepare the customer questions from Stage 1/2 records and the actual project Go selection."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

SELECT_GO = Path(__file__).resolve().parents[1] / "environment-prepare/scripts/select_project_go.py"
EMPTY = re.compile(r"(?:无待确认项|无待决策项|没有待确认项|no pending (?:items|questions))", re.I)


def scalar(text):
    value = text.strip()
    if value.startswith('"'):
        value, end = json.JSONDecoder().raw_decode(value)
        trailer = text.strip()[end:].strip()
        if not isinstance(value, str) or trailer and not trailer.startswith("#"):
            raise ValueError("Invalid quoted text")
        return value
    if value.startswith("'"):
        match = re.fullmatch(r"'((?:''|[^'])*)'(?:\s+#.*)?", value)
        if not match:
            raise ValueError("Invalid single-quoted text")
        return match[1].replace("''", "'")
    return re.split(r"\s+#", value, maxsplit=1)[0]


def yaml_rows(block):
    """Parse the documented list of flat records with nested options, using only the standard library."""
    rows = []
    lines = block.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if not line.strip() or line.lstrip().startswith("#") or line.strip() in ("---", "...", "[]"):
            continue
        match = re.fullmatch(r"( *)(- )?([\w-]+):(?:\s+(.*)|\s*)", line)
        if not match:
            raise ValueError(f"Unsupported pending-item field on line {index}; rewrite it as a JSON record")
        indent, entry, key, value = match.groups()
        value = value or ""
        if entry and not indent:
            row = {}
            rows.append(row)
            field = row
        elif len(indent) == 2 and not entry and rows:
            field = rows[-1]
        elif entry and len(indent) == 4 and rows and isinstance(rows[-1].get("options"), list):
            field = {}
            rows[-1]["options"].append(field)
        elif not entry and len(indent) == 4 and rows and isinstance(rows[-1].get("decision"), dict):
            field = rows[-1]["decision"]
        elif len(indent) == 6 and not entry and rows and rows[-1].get("options"):
            field = rows[-1]["options"][-1]
        else:
            raise ValueError(f"Unexpected pending-item indentation on line {index}")
        if key in field:
            raise ValueError(f"Repeated pending-item field {key}")
        if key == "options" and not value:
            field[key] = []
        elif key == "decision" and not value:
            field[key] = {}
        elif value in ("|", "|-", "|+", ">", ">-", ">+"):
            parts = []
            while index < len(lines) and (not lines[index].strip()
                    or len(lines[index]) - len(lines[index].lstrip()) > len(indent)):
                parts.append(lines[index].strip())
                index += 1
            field[key] = (" " if value[0] == ">" else "\n").join(parts).strip()
        else:
            field[key] = scalar(value)
    return rows


def pending_items(path, switches=False):
    content = path.read_text(encoding="utf-8-sig").strip()
    if content.startswith("["):
        blocks = [("json", content)]
    else:
        formats = "yaml|yml|json|" if switches else "yaml|yml|json"
        blocks = re.findall(r"(?ms)^\s*```(" + formats + r")[ \t]*\r?\n(.*?)^\s*```[ \t]*$", content)
        if not blocks and content.startswith("- "):
            blocks = [("yaml", content)]
    if not blocks:
        empty_lines = [line.strip(" #>*-。.!！") for line in content.splitlines()]
        if switches and not any("dep_name" in line for line in empty_lines) and any(
                re.fullmatch(r"无待切换项|无待切换依赖|无待确认项|no pending switches", line, re.I) for line in empty_lines):
            return []
        if any(EMPTY.fullmatch(line) for line in empty_lines) and not re.search(r"(?m)^\s*[-|]\s*(?:id:|(?:dep|env)_)|[?？]", content):
            return []
        raise ValueError("No structured pending records or explicit empty list; reconstruct the list from the report")
    items = []
    for fmt, body in blocks:
        records = json.loads(body) if fmt == "json" else yaml_rows(body)
        if not isinstance(records, list):
            raise ValueError("Expected a list of pending items")
        items.extend(records)
    return items


def switch_authorities(path):
    """Read exact scoped decisions in the existing user ledger; historical hits never authorize switches."""
    if not path.exists():
        return []
    authorities = []
    contents = path.read_text(encoding="utf-8-sig")
    header = r"^[ \t]*```dependency-decisions[ \t]*\r?$"
    blocks = re.findall(header + r"\n(.*?)^[ \t]*```[ \t]*\r?$", contents, re.M | re.S)
    if len(blocks) != len(re.findall(header, contents, re.M)):
        raise ValueError("Incomplete dependency-decisions record in user_decisions.txt")
    for block in blocks:
        rows = json.loads(block)
        if not isinstance(rows, list):
            raise ValueError("dependency-decisions must contain a JSON list")
        for row in rows:
            required = {"decision_id", "source", "action", "scope", "selected_option", "evidence"}
            optional = {"switch_id", "route"}
            if (not isinstance(row, dict) or set(row) - required - optional or not required <= row.keys()
                    or not all(isinstance(v, str) and v.strip() for v in row.values())
                    or row["action"] != "dependency_change" or row["source"] != "user"
                    or row["selected_option"] not in {"keep", "switch", "delegate"}
                    or row["selected_option"] == "switch" and not row.get("switch_id")):
                raise ValueError("核对 user_decisions.txt 中的依赖范围、动作、真实决定及证据；直接切换须绑定 switch_id。")
            authorities.append(row)
    return authorities


def dependency_switches(rows, pending, authorities):
    questions, dispositions = [], []
    seen = set()
    for item in pending:
        valid_item(item)
    for row in rows:
        fields = ("dep_name", "current_ref", "arm_branch", "arm_url", "switch_action", "route")
        if not isinstance(row, dict) or any(not isinstance(row.get(k, ""), str) for k in fields):
            raise ValueError("待切换项需要具体依赖、当前引用、候选引用及动作")
        values = {k: row.get(k, "").strip() for k in fields}
        name, current = values["dep_name"], values["current_ref"]
        target = " ".join(v for v in (values["arm_branch"], values["arm_url"]) if v not in ("", "-", "—"))
        action = values["switch_action"]
        if not name or not current or not action or not target:
            raise ValueError("待切换项缺少依赖名、当前/目标引用或动作")
        identity = hashlib.sha256(json.dumps(values, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:20]
        identifier = "dep_switch_" + identity
        if identifier in seen:
            continue
        seen.add(identifier)
        match = [d for d in authorities if d["scope"] in (name, "*") and d.get("switch_id", identifier) == identifier
                 and ("route" not in d or d["route"] == values["route"])]
        # A scope-wide delegation cannot override a direct refusal.
        authority = min(match, key=lambda d: ("keep", "switch", "delegate").index(d["selected_option"]), default=None)
        disposition = {"id": identifier, **values, "source": row.get("source") or "stage_2_switch_list.md",
                       "selected_option": authority["selected_option"] if authority else "pending"}
        if authority:
            disposition["authority"] = authority["decision_id"]
        dispositions.append(disposition)
        # An independently worded additional permission concerning the same library must remain a question.
        related = [item for item in pending if item["id"] == identifier or
                   isinstance(item.get("decision"), dict) and item["decision"].get("switch_id") == identifier]
        for item in related:
            decision = item.get("decision") or {}
            if (not isinstance(decision, dict) or decision.get("action") != "dependency_change" or decision.get("subject") != name
                    or item.get("route", values["route"]) != values["route"]
                    or user_actions(item["question"]) != {"dependency_change"}):
                raise ValueError(f"待确认项与待切换清单的依赖或范围不符：{identifier}")
            pending.remove(item)
        if not authority:
            question = {"id": identifier, "category": "依赖变更", "scope": name,
                "decision": {"action": "dependency_change", "subject": name,
                             "evidence": f"{disposition['source']}；{action}"},
                "question": f"是否将依赖 {name} 从 {current} 切换到 {target}？",
                "options": [{"id": "switch", "label": f"切换至 {target}"},
                            {"id": "keep", "label": f"保留 {current}"}]}
            # Retain additional choices collected in Stage 2 (e.g. a compatible local dependency).
            options = {option["id"]: option for option in question["options"]}
            for item in related:
                for option in item["options"]:
                    if option["id"] not in {"keep", "switch"}:
                        if option["id"] in options and options[option["id"]] != option:
                            raise ValueError(f"同一切换的选项 ID 指向不同方案：{identifier}")
                        options[option["id"]] = option
            questions.append({**question, "options": list(options.values())})
    return questions, dispositions


def valid_item(item):
    if (not isinstance(item, dict)
            or any(not isinstance(item.get(k), str) or not item[k].strip() for k in ("id", "category", "question"))
            or not isinstance(item.get("options"), list) or not item["options"]):
        raise ValueError("Each pending item needs id, category, question and options")
    options = set()
    for option in item["options"]:
        if (not isinstance(option, dict) or
                any(not isinstance(option.get(k), str) or not option[k].strip() for k in ("id", "label")) or
                option["id"] in options):
            raise ValueError("Options need distinct IDs and nonempty labels")
        options.add(option["id"])


# Classify the decision expressed by the question, not incidental terms in its context.
GO = re.compile(r"(?<![\w])go(?:\.mod|\s*\d+(?:\.\d+)+)?(?![a-z])", re.I | re.ASCII)
ASM = re.compile(r"(?:\btext\b|plan\s*9|汇编|assembly|asm\b)", re.I | re.ASCII)
WORD = re.compile(r"\bword\b", re.I | re.ASCII)
SCOPE = re.compile(r"范围|覆盖哪些|哪些.{0,30}(?:迁移|纳入)|是否.{0,14}(?:纳入|新增|迁移|保留|实现)|"
                   r"只迁移|全量迁移|是否.{0,20}补.{0,18}实现|scope|which.{0,45}(?:migrat|includ)|"
                   r"whether.{0,35}migrat|migrat.{0,25}all reachable", re.I)
VERSIONS = re.compile(r"工具链|版本|go\.mod|sdk|toolchain|version|download.{0,15}go|下载.{0,12}go", re.I)
EXTERNAL_TOOL = re.compile(r"(?:下载|安装|联网|download|install).{0,30}(?:编码器|clang|llvm|qemu|devkit|"
                           r"其他工具|依赖|encoder|external tool|dependency|package)", re.I)
PUBLIC_CONTRACT = re.compile(r"(?:改变|改动|放宽|修改|change|relax).{0,18}(?:公开|接口|数值|兼容合同|"
                             r"public|contract|numeric semantics)", re.I)
EXPLICIT_VENDOR = re.compile(r"(?:用户(?:明确)?(?:要求|指定)|强制|必须使用|require[ds]?|mandated).{0,40}"
                             r"(?:特定|指定|发行方|发行版|签名|供应商|distribution|vendor|signed)", re.I)
KINDS = {"plan9_text_scope", "sve_encoding", "project_go"}

# Each permitted topic needs an actual user-owned decision in the question itself.
# Topic labels, contexts and options about a technical implementation do not establish that boundary.
CUSTOMER_ACTIONS = {
    "tool_acquisition": (r"下载|安装|准备|提供.{0,6}路径|download|install|provision",
                         r"编译器|编码器|工具|工具包|clang|llvm|gcc|cmake|bazel|devkit|qemu|encoder|compiler|package|tool"),
    "dependency_change": (r"替换|升级|降级|切换|变更|改用|更换|采用|替代|换用|"
                          r"replace|switch|upgrad|downgrad|substitut|vendor",
                          r"依赖|第三方|模块|分支|库|版本|dependency|dependencies|module|library|commit|branch"),
    "resource_access": (r"访问|授权联网|提供|允许.{0,10}联网|开放|连接|access|permission|connect|grant",
                        r"私有|凭据|账号|账户|网络|联网|外网|仓库|模块源|服务器|credential|network|repository|private"),
    "public_contract": (r"公开|公共|公有|对外|\bapi\b|输出|兼容旧客户端|字节|精度|数值|稳定性保证|"
                        r"public|observabl|output|precision|on.disk|wire.format",
                        r"语义|兼容|一致|等价|返回值|行为|约定|保证|定义|"
                        r"contract|compatib|behaviou?r|return value|equivalen|identical|must|allow"),
    "performance_acceptance": (r"性能|吞吐|延迟|benchmark|performance|throughput|latency",
                               r"验收|标准|目标|门槛|预算|指标|口径|acceptance|target|criterion|budget|threshold"),
    "target_environment": (r"机器|执行机|目标机|服务器|平台|host|server|platform",
                           r"是否.{0,24}(?:切换|指定|更换|继续使用)|提供.{0,14}(?:目标机|服务器)|"
                           r"哪(?:台|个).{0,16}(?:机器|平台|目标机)|which.{0,24}(?:host|server|platform)"),
}


def user_actions(question):
    # The last clause in each question states the requested action. An incidental reference
    # to an API or an installer in the background cannot authorize an unrelated choice.
    actions = set()
    for sentence in re.split(r"[?？]", question):
        clause = re.split(r"[。；;]", sentence.strip())[-1]
        focus = re.split(r"[,，]", clause)[-1]
        for action, patterns in CUSTOMER_ACTIONS.items():
            action_pattern, subject_pattern = patterns if action in {
                "tool_acquisition", "dependency_change", "resource_access"} else reversed(patterns)
            if re.search(action_pattern, focus, re.I | re.ASCII) and re.search(subject_pattern, clause, re.I | re.ASCII):
                actions.add(action)
    return actions


FIXED_ALTERNATIVE = re.compile(
    r"(?:不启用任何|不新增|不生成|放弃全部).{0,15}(?:arm64|plan\s*9|汇编)|"
    r"(?:只|仅|全部|部分)迁移.{0,15}(?:TEXT|汇编函数)|只用纯\s*Go\s*回退|"
    r"(?:不授权|允许|禁止|拒绝).{0,5}\bWORD\b|(?:选用|改用|使用已安装的)\s*Go\s*\d|"
    r"skip (?:all )?(?:arm64 )?assembly|migrate only .{0,15}(?:TEXT|functions)", re.I | re.ASCII)


def automatic_kinds(item):
    identifier = item["id"].lower()
    query = item["question"]
    terms = set(re.split(r"[^a-z0-9]+", identifier))
    kind = (item.get("decision") or {}).get("action")
    kinds = {kind} if kind in KINDS else set()
    if ("go" in terms and terms & {"version", "sdk", "toolchain", "download", "project", "distribution", "vendor",
                                    "provenance", "provider", "flavor"}
            or GO.search(query) and VERSIONS.search(query)
            and re.search(r"(?:选|使用哪|采用哪|是否接受).{0,18}(?:版本|工具链|go\b|sdk)|(?:安装|下载).{0,12}\bgo|"
                          r"which.{0,15}(?:go|version|toolchain)|(?:choose|select|install|download).{0,12}\bgo",
                          query, re.I | re.ASCII)):
        kinds.add("project_go")
    if ("word" in terms and terms & {"sve", "authorization", "encoding", "plan9"}
            or WORD.search(item["category"])
            or WORD.search(query) and re.search(r"sve|助记符|编码|汇编器|mnemonic|encod|assembler", query, re.I)):
        kinds.add("sve_encoding")
    if ("scope" in terms and terms & {"plan9", "asm", "assembly", "text"}
            or (ASM.search(query) or "plan9" in terms) and SCOPE.search(query)
            and "native" not in terms and item.get("route") != "native"):
        kinds.add("plan9_text_scope")
    return kinds


def resolve(items, go):
    questions, automatic, issues = [], [], []
    seen = {}
    for item in items:
        valid_item(item)
        identifier = item["id"]
        if identifier in seen:
            if item != seen[identifier]:
                issues.append({"id": identifier, "reason": "同一问题 ID 内容不同，核对范围和选项后重新生成。"})
            continue
        seen[identifier] = item
        declaration = item.get("decision")
        if declaration is not None and (not isinstance(declaration, dict) or
                not isinstance(declaration.get("action"), str) or
                not all(isinstance(declaration.get(k), str) and declaration[k].strip() for k in ("subject", "evidence"))):
            issues.append({"id": identifier, "reason": "补齐 decision 的 action、具体 subject 和 evidence。"})
            continue
        kinds = automatic_kinds(item)
        actions = user_actions(item["question"])
        stated = (declaration or {}).get("action")
        # Mixed permissions are never discarded or forwarded together with a fixed technical policy.
        if "project_go" in kinds and EXPLICIT_VENDOR.search(item["question"]):
            issues.append({"id": identifier, "reason": "核对既有发行方约束和本机 SDK；独立的外部授权单列，保留用户原约束。"})
        elif kinds and (EXTERNAL_TOOL.search(item["question"]) or PUBLIC_CONTRACT.search(item["question"])):
            issues.append({"id": identifier, "reason": "将仍需决定的独立授权或公开契约拆成单独记录，重新生成清单。"})
        elif kinds and actions - {"tool_acquisition"}:
            issues.append({"id": identifier, "reason": "将真实用户决定与自动技术规则分为两项，保留各自依据。"})
        elif kinds:
            automatic.append({"id": identifier, "rules": sorted(kinds)})
        elif actions and (not stated or stated in actions):
            options = [option for option in item["options"] if not FIXED_ALTERNATIVE.search(option["label"])]
            if options:
                questions.append({k: item[k] for k in ("id", "category", "question", "scope", "route", "decision")
                                  if k in item} | {"options": options})
            else:
                issues.append({"id": identifier, "reason": "选项只涉及已自动确定的技术事项，请补齐真实授权的选项。"})
        else:
            issues.append({"id": identifier, "reason": "核实具体待授权的外部操作、业务契约或验收条件；技术选择按规则处理。"})
    if go["status"] == "download_required":
        target = go.get("requested")
        name = f"Go {target}" if target else "兼容项目的 Go"
        questions.insert(0, {"id": "env_go_download", "category": "Go 下载",
            "question": f"本机未找到可用的 {name}。是否允许在工作目录下载并准备该工具链？",
            "options": [{"id": "download", "label": "允许下载到工作目录"},
                        {"id": "provide_path", "label": "提供已安装的兼容 Go 路径"},
                        {"id": "decline", "label": "不下载"}]})
    elif go["status"] != "selected":
        issues.append({"id": "project_go", "reason": go.get("reason", "核对项目配置并重新运行本机 Go 选择器。")})
    return questions, automatic, issues


def go_selection(args, reports):
    command = [sys.executable, "-B", str(SELECT_GO), "--project-root", str(args.project_root)]
    prior = reports / "project-go.json"
    if prior.exists():
        entry = json.loads(prior.read_text(encoding="utf-8"))
        if not isinstance(entry, dict):
            raise ValueError("Invalid stage 1 project-go.json")
        if entry.get("status") == "selected" or entry.get("project_go"):
            command.extend(["--verify-lock", str(prior)])
    for candidate in args.candidate:
        command.extend(["--candidate", str(candidate)])
    for directory in args.sdk_dir:
        command.extend(["--sdk-dir", str(directory)])
    if args.go_work:
        command.extend(["--go-work", args.go_work])
    result = subprocess.run(command, capture_output=True, text=True, env={**os.environ, "WORK_DIR": str(reports.parent)})
    if result.returncode:
        raise ValueError(result.stderr.strip() or "Local Go selection failed")
    return json.loads(result.stdout)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--go-work")
    parser.add_argument("--candidate", type=Path, action="append", default=[])
    parser.add_argument("--sdk-dir", type=Path, action="append", default=[])
    args = parser.parse_args(argv)
    work = args.work_dir.resolve()
    reports = work / "reports"
    writable = work.is_dir() and reports.resolve() == reports and not reports.is_relative_to(args.project_root.resolve())
    result = {"status": "needs_preparation", "automatic": [], "questions": [], "issues": [],
              "policy": {"plan9_text_scope": "all_reachable", "sve_encoding": "probe_native_then_word"}}
    try:
        if not writable:
            raise ValueError("Keep the stage-3 report directory in the migration workspace outside the original project")
        items = []
        for stage in (1, 2):
            path = reports / f"stage_{stage}_pending_items.md"
            try:
                items.extend(pending_items(path))
            except (OSError, ValueError) as exc:
                result["issues"].append({"file": path.name, "reason": str(exc)})
        switches = reports / "stage_2_switch_list.md"
        result["switch_list_status"] = "present" if switches.exists() else "missing_legacy"
        # The current Stage 1/2 handoff always writes both files, including explicit empty lists.
        if not switches.exists() and (reports / "project-go.json").exists():
            result["issues"].append({"file": switches.name, "reason": "从阶段 2 分析恢复待切换清单，无项时写空列表。"})
        switch_questions, result["switches"] = dependency_switches(
            pending_items(switches, switches=True) if switches.exists() else [],
            items, switch_authorities(reports / "user_decisions.txt"))
        selected = go_selection(args, reports)
        result["go"] = {k: selected[k] for k in ("status", "requested", "project_go", "version", "reason", "identity",
                                                 "lock_status", "reuse_prior_evidence") if k in selected}
        questions, automatic, issues = resolve([*items, *switch_questions], selected)
        result.update(automatic=automatic, questions=questions)
        result["issues"].extend(issues)
        if not result["issues"]:
            result["status"] = "needs_confirmation" if questions else "ready"
    except (OSError, ValueError) as exc:
        result["issues"].append({"reason": str(exc)})
    if result["issues"]:
        result["questions"] = []
    if writable:
        try:
            reports.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=reports, delete=False) as out:
                json.dump(result, out, ensure_ascii=False, indent=2)
                out.write("\n")
            os.replace(out.name, reports / "stage_3_questions.json")
        except OSError as exc:
            result.update(status="needs_preparation", questions=[])
            result["issues"].append({"reason": str(exc)})
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result["status"] == "needs_preparation")


if __name__ == "__main__":
    sys.exit(main())
