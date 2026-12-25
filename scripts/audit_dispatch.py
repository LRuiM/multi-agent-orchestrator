from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import stat
import sys
from pathlib import Path
from typing import Any


def _load_pt() -> Any:
    module_path = Path(__file__).resolve().with_name("prompt_transport.py")
    spec = importlib.util.spec_from_file_location("prompt_transport", module_path)
    if not spec or not spec.loader:
        raise RuntimeError(f"Cannot load sibling module {module_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


PT = _load_pt()

SUPPORTED_OUTPUT_MODES = {
    "codex_jsonl_to_blockers",
    "codebuddy_json_to_blockers",
    "auto_json_to_blockers",
}


def checked_path(root: Path, relative: str) -> Path:
    """Check each component before opening a file or creating a directory."""
    if not isinstance(relative, str) or not relative or "\\" in relative or ":" in relative:
        raise ValueError(f"Invalid project path: {relative}")
    path = root
    for part in relative.split("/"):
        if part in ("", ".", "..") or part != part.strip() or part.endswith("."):
            raise ValueError(f"Invalid project path: {relative}")
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Linked path prohibited: {relative}")
    path.resolve().relative_to(root.resolve())
    return path


def _validate_checker_cli_semantics(command: list[str], checker: dict[str, Any]) -> None:
    """Semantic validation for read-only ephemeral Checker CLIs (replaces brittle exact argv lock)."""
    if not command:
        raise ValueError("Empty checker command")
    if any(tok in {"resume", "--resume", "--continue", "-c=resume"} for tok in command):
        raise ValueError("Independent audit forbids session resume")
    if any(tok in {"--dangerously-bypass-approvals-and-sandbox", "--full-auto", "--approve-for-me", "workspace-write", "danger-full-access"} for tok in command):
        raise ValueError("Independent audit forbids write-capable or sandbox-bypass flags")

    if PT.is_codex_command(command):
        if "--ephemeral" not in command:
            raise ValueError("Codex independent audit requires --ephemeral")
        if "--no-subagents" not in command:
            raise ValueError("Codex independent audit requires --no-subagents")
        if "--json" not in command:
            raise ValueError("Codex independent audit requires --json")
        if not PT.command_enforces_read_only(command):
            raise ValueError("Codex independent audit requires read-only sandbox")
        models = PT.extract_models(command)
        if len(models) != 1 or not models[0].strip():
            raise ValueError("Codex independent audit requires exactly one explicit -m/--model")
    elif PT.is_codebuddy_command(command):
        if not any(tok in {"-p", "--print"} for tok in command):
            raise ValueError("CodeBuddy independent audit requires non-interactive -p/--print")
        has_json_fmt = (
            "--output-format=json" in command
            or any(command[i] == "--output-format" and i + 1 < len(command) and command[i + 1] == "json" for i in range(len(command)))
        )
        if not has_json_fmt:
            raise ValueError("CodeBuddy independent audit requires --output-format json")
        if "--no-session-persistence" not in command:
            raise ValueError("CodeBuddy independent audit requires --no-session-persistence")
        if not PT.command_enforces_read_only(command):
            raise ValueError("CodeBuddy independent audit must enforce read-only tool policy")
    elif str(checker.get("adapter_id", "")).startswith("codex_"):
        raise ValueError("Expected direct Codex launcher for codex_* adapter_id")
    elif "--ephemeral" not in command and "--no-session-persistence" not in command:
        raise ValueError("Expected an ephemeral/non-persistent session flag (--ephemeral or --no-session-persistence)")


def check_dispatch(config: dict[str, Any]) -> str:
    checker = config["checker"]
    gate = config["verify_cmd"]
    if len(gate) != 7 or gate[:6] != ["python", "-I", "_tools/verify_stage.py", "--stage", "all", "--task"]:
        raise ValueError("Expected the project verify_stage.py --stage all --task gate")
    task = gate[-1]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", task):
        raise ValueError("Invalid task ID")
    if config.get("max_rounds", 1) != 1:
        raise ValueError("One dispatch per invocation")
    if checker.get("session_resume") is not False or any(k in checker for k in (
        "resume_command", "prompt_layers", "prompt", "thin_prompt", "thread_id"
    )):
        raise ValueError("Independent audit requires a fresh session and a file index")
    if checker.get("prompt_transport") != "stdin":
        raise ValueError("Independent audit requires stdin prompt_transport")
    output_mode = checker.get("output_mode", "auto_json_to_blockers")
    if output_mode not in SUPPORTED_OUTPUT_MODES:
        raise ValueError(f"Unsupported checker output_mode: {output_mode}")
    if checker.get("dispatch_mode") != "independent_audit":
        raise ValueError("Expected dispatch_mode == independent_audit")
    if checker.get("usage_accounting", "per_turn") != "per_turn":
        raise ValueError("Fresh session requires per_turn usage_accounting")
    _validate_checker_cli_semantics(list(checker["command"]), checker)
    if not checker.get("audit") or not isinstance(checker["audit"], dict):
        raise ValueError("Missing audit scope")
    return task


def snapshot(root: Path, paths: list[str]) -> dict[str, str]:
    files = {}
    for name in paths:
        path = checked_path(root, name)
        if not path.is_file():
            raise ValueError(f"Missing audit evidence: {name}")
        files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def _resolve_audit_template(root: Path) -> Path:
    for rel in ("templates/independent_audit_prompt.md", "templates/independent_design_audit_prompt.md"):
        candidate = checked_path(root, rel)
        if candidate.is_file():
            return candidate
    raise ValueError("Missing audit prompt template (templates/independent_audit_prompt.md)")


def prepare(root: Path, directory: Path, task: str, checker: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    state = json.loads(checked_path(root, "decisions/task_state.json").read_text("utf-8"))
    entry = state["tasks"][task]
    revision = entry["revision"]
    gate = entry.get("verify_cmd_result") or entry.get("last_verify")
    if entry.get("halted_reason") or entry.get("halt_reason") or not gate or gate.get("revision", revision) != revision or gate.get("exit_code", 0) != 0:
        raise ValueError("Missing successful gate for current revision")
    audit = checker["audit"]
    if set(audit) - {"files", "checks", "previous_review", "diff"}:
        raise ValueError("Unexpected audit fields")
    files = audit["files"]
    checks = audit["checks"]
    if not isinstance(files, list) or not files or not isinstance(checks, dict) or not checks:
        raise ValueError("Audit requires files and criteria")
    if any(not re.fullmatch(r"[\w.-]{1,80}", key) or not isinstance(value, str)
           or not value.strip() or len(value) > 300 or "\n" in value for key, value in checks.items()):
        raise ValueError("Invalid audit criterion")
    for name in files:
        norm = name.lower()
        if (
            norm.startswith((".git/", ".codex/", ".agents/", "review_loop/runs/", "review_loop/config.local.json", ".snapshots/review_"))
            or norm in {"review_loop/state.json", "review_loop/review_blockers.md", "decisions/task_state.json"}
            or re.search(r"(^|/)blind/", norm)
        ):
            raise ValueError(f"Out-of-scope audit file: {name}")
    evidence = (directory / "verify.stdout.log").relative_to(root).as_posix()
    evidence_paths = [*files, evidence]
    ref_paths: list[str] = []
    index: dict[str, Any] = {"task_id": task, "revision": revision, "checks": checks, "gate_evidence": evidence}
    previous = entry.get("reviewer_verdict") or entry.get("review") or {}
    if previous.get("prefix", previous.get("verdict", "")).startswith(("CHANGES_REQUESTED", "STATUS: FAIL")):
        if not audit.get("previous_review") or audit["previous_review"] != previous.get("report_ref", previous.get("file")):
            raise ValueError("Re-audit requires the recorded previous verdict")
    if audit.get("previous_review") or audit.get("diff"):
        if not audit.get("previous_review") or not audit.get("diff", "").endswith((".diff", ".patch")):
            raise ValueError("Re-audit requires prior verdict and a .diff/.patch path")
        for key in ("previous_review", "diff"):
            index[key] = audit[key]
            ref_paths.append(audit[key])
    overlap = set(evidence_paths) & set(ref_paths)
    if overlap:
        raise ValueError(f"Reference file cannot be listed as PASS evidence: {sorted(overlap)[0]}")
    index["files"] = snapshot(root, evidence_paths)
    index["reference_files"] = snapshot(root, ref_paths) if ref_paths else {}
    name = (directory / "audit_index.json").relative_to(root).as_posix()
    path = checked_path(root, name)
    path.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    template = _resolve_audit_template(root).read_text("utf-8")
    prompt = template.strip() + f"\n任务 {task}，版本 v{revision}，清单 {name}，SHA-256 {digest}\n"
    return prompt, {
        "audit_index": name,
        "index_sha256": digest,
        "revision": revision,
        "output_mode": checker.get("output_mode", "auto_json_to_blockers"),
    }


_BLOCKED_MCP_SERVERS = {"cua_repl", "chrome-devtools", "browser", "computer-use", "unified-computer-use"}
_BLOCKED_MCP_TOKENS = (
    "cua.getstate", "cua.listwindows", "cua.getapp", "getaxstate",
    "getscreenshot", ".click(", "typetext", "playwright", "chrome-devtools",
)
_WRITE_CMD_TOKENS = (
    "set-content", "add-content", "out-file", "remove-item", "move-item",
    "copy-item", "new-item", "git commit", "git push", "git reset", "rm -",
)
_READ_CMD_RE = re.compile(
    r"(?i)\b(?:get-content|gc|get-filehash|get-item|select-string|cat|type|head|tail|sed|awk|rg|findstr|certutil|sha256sum|nl|jq)\b"
    r"|\bgit\s+(?:diff|show|cat-file|log)\b"
    r"|python\S*\s.*(?:read_text|read_bytes|open\(|sha256|hashlib|json\.load)"
)
_ECHO_ONLY_RE = re.compile(r"(?i)^\s*(?:echo|write-output|write-host|printf)\b")


def _is_read_command(cmd_text: str) -> bool:
    stripped = cmd_text.strip()
    if any(t in stripped.lower() for t in _WRITE_CMD_TOKENS):
        return False
    ps_match = re.match(r'(?is)^.*?powershell(?:\.exe)?["\']?\s+(?:-\S+\s+)*-command\s+"(.*)"\s*$', stripped)
    inner = ps_match.group(1).strip() if ps_match else stripped
    if _ECHO_ONLY_RE.match(inner) and ";" not in inner and "|" not in inner:
        return False
    return bool(_READ_CMD_RE.search(inner))


def _path_mentioned(text: str, allowed_paths: set[str]) -> bool:
    norm = re.sub(r"/{2,}", "/", text.replace("\\", "/"))
    for rel in allowed_paths:
        pattern = r"(?<![A-Za-z0-9_./-])" + re.escape(rel) + r"(?![A-Za-z0-9_./-])"
        if re.search(pattern, norm):
            return True
    return False


def _extract_evidence_path(cell: str) -> str:
    raw = cell.strip()
    match = re.match(r"^`([^`]+)`(?:\s|[、,，;；]|$)", raw)
    target = match.group(1).strip() if match else re.split(r"[\s、,，;；]", raw, maxsplit=1)[0].strip()
    return target.split("#", 1)[0].strip()


def _normalize_usage(raw: dict[str, Any] | None) -> dict[str, int]:
    if not isinstance(raw, dict):
        raise ValueError("Missing token usage")
    total = raw.get("input_tokens")
    cached = raw.get("cached_input_tokens", raw.get("cache_read_input_tokens"))
    if total is None or cached is None:
        raise ValueError("Missing token usage")
    if isinstance(total, bool) or isinstance(cached, bool) or not isinstance(total, int) or not isinstance(cached, int) or not 0 <= cached <= total:
        raise ValueError("Invalid token usage")
    return {"input_tokens": total, "cached_input_tokens": cached}


def _check_blocked_mcp(server: str, args_obj: Any) -> None:
    s_low = server.lower()
    args_text = json.dumps(args_obj, ensure_ascii=False).lower()
    if s_low in _BLOCKED_MCP_SERVERS or any(tok in args_text for tok in _BLOCKED_MCP_TOKENS):
        raise ValueError(f"Prohibited MCP/desktop/browser tool call: {server or 'unknown'}")


def _inspect_codex_jsonl(
    stdout: str,
    *,
    allowed_paths: set[str] | None = None,
    audit_index_path: str | None = None,
) -> tuple[str, str, dict[str, int], dict[str, Any]]:
    events = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    if any(not isinstance(event, dict) for event in events):
        raise ValueError("Expected JSON object events")
    lifecycle = [event.get("type") for event in events if not str(event.get("type", "")).startswith("item.")]
    if lifecycle != ["thread.started", "turn.started", "turn.completed"]:
        raise ValueError("Expected exactly one completed Codex turn")

    match_paths = set(allowed_paths or set())
    if audit_index_path:
        match_paths.add(audit_index_path)

    final_messages: list[str] = []
    sandbox_warnings: list[str] = []
    tool_call_count = 0
    read_evidence_calls = 0

    for event in events:
        etype = event.get("type")
        item = event.get("item", {})
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == "error":
            if item.get("severity") != "warning":
                raise ValueError("Checker error")
            sandbox_warnings.append(str(item.get("message", ""))[:300])
        elif etype == "item.completed" and itype == "agent_message":
            if item.get("phase") == "final_answer":
                final_messages.append(str(item.get("text", "")))
        elif itype in {"command_execution", "tool_call", "mcp_tool_call"}:
            if itype == "mcp_tool_call":
                _check_blocked_mcp(str(item.get("server", "")), item.get("arguments", ""))
            if etype == "item.completed":
                tool_call_count += 1
                if match_paths and item.get("status") not in {"failed", "error", "in_progress"}:
                    if itype == "command_execution":
                        cmd_text = str(item.get("command", ""))
                        output_text = str(item.get("aggregated_output", "")).strip()
                        if item.get("exit_code") == 0 and output_text and _is_read_command(cmd_text):
                            # Recognize both direct indexed-file reads and batch readers driven by audit_index.json
                            if _path_mentioned(cmd_text, match_paths) or (
                                allowed_paths and _path_mentioned(output_text, allowed_paths)
                            ):
                                read_evidence_calls += 1
                    else:
                        payload = json.dumps(
                            {k: item.get(k) for k in ("arguments", "command", "path", "file")},
                            ensure_ascii=False,
                        )
                        if _is_read_command(payload) and _path_mentioned(payload, match_paths):
                            read_evidence_calls += 1

    if len(final_messages) != 1 or not events[0].get("thread_id"):
        raise ValueError("Expected exactly one final_answer agent_message and thread_id")
    usage = _normalize_usage(events[-1].get("usage"))
    diag = {
        "format": "codex_jsonl",
        "sandbox_warning_count": len(sandbox_warnings),
        "sandbox_warnings": sandbox_warnings,
        "tool_call_count": tool_call_count,
        "read_evidence_calls": read_evidence_calls,
    }
    return final_messages[0].rstrip(), str(events[0]["thread_id"]), usage, diag


def _inspect_codebuddy_json(
    stdout: str,
    *,
    allowed_paths: set[str] | None = None,
    audit_index_path: str | None = None,
) -> tuple[str, str, dict[str, int], dict[str, Any]]:
    payload = json.loads(stdout.strip())
    items = payload if isinstance(payload, list) else ([payload] if isinstance(payload, dict) else [])
    if not items:
        raise ValueError("Expected CodeBuddy JSON object or array")

    match_paths = set(allowed_paths or set())
    if audit_index_path:
        match_paths.add(audit_index_path)

    result_item: dict[str, Any] | None = None
    tool_call_count = 0
    read_evidence_calls = 0
    read_tool_names = {"read", "read_file", "view_file", "grep", "glob", "find_by_name", "rg"}

    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "result":
            result_item = item
        # Inspect assistant tool_use blocks when emitted in CodeBuddy JSON array output
        msg = item.get("message") if isinstance(item.get("message"), dict) else item
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                tool_call_count += 1
                tname = str(block.get("name", "")).lower()
                tinput = block.get("input", {})
                if tname.startswith("mcp__") or tname in _BLOCKED_MCP_SERVERS:
                    _check_blocked_mcp(tname, tinput)
                inp_text = json.dumps(tinput, ensure_ascii=False)
                if any(tok in inp_text.lower() for tok in _BLOCKED_MCP_TOKENS):
                    _check_blocked_mcp(tname, tinput)
                if tname in read_tool_names and match_paths and _path_mentioned(inp_text, match_paths):
                    read_evidence_calls += 1
                elif tname in {"bash", "shell", "powershell", "run_command"} and isinstance(tinput, dict):
                    cmd_text = str(tinput.get("command", ""))
                    if _is_read_command(cmd_text) and match_paths and _path_mentioned(cmd_text, match_paths):
                        read_evidence_calls += 1

    if result_item is None and isinstance(payload, dict) and "result" in payload:
        result_item = payload
    if not result_item:
        raise ValueError("Missing type=result entry in CodeBuddy JSON output")
    if result_item.get("is_error"):
        raise ValueError("CodeBuddy checker reported is_error=true")
    text = str(result_item.get("result", "")).rstrip()
    if not text:
        raise ValueError("Empty CodeBuddy result text")
    session_id = str(result_item.get("session_id") or result_item.get("thread_id") or "").strip()
    if not session_id:
        raise ValueError("Missing session_id/thread_id in CodeBuddy output")
    usage = _normalize_usage(result_item.get("usage"))
    diag = {
        "format": "codebuddy_json",
        "sandbox_warning_count": 0,
        "sandbox_warnings": [],
        "tool_call_count": tool_call_count,
        "read_evidence_calls": read_evidence_calls,
    }
    return text, session_id, usage, diag


def inspect_turn(
    stdout: str,
    *,
    allowed_paths: set[str] | None = None,
    audit_index_path: str | None = None,
    output_mode: str = "auto_json_to_blockers",
) -> tuple[str, str, dict[str, int], dict[str, Any]]:
    raw = stdout.strip()
    if not raw:
        raise ValueError("Empty checker stdout")
    if output_mode == "codex_jsonl_to_blockers":
        return _inspect_codex_jsonl(raw, allowed_paths=allowed_paths, audit_index_path=audit_index_path)
    if output_mode == "codebuddy_json_to_blockers":
        return _inspect_codebuddy_json(raw, allowed_paths=allowed_paths, audit_index_path=audit_index_path)
    # auto_json_to_blockers: single JSON array/object -> CodeBuddy; multi-line JSONL with thread.started -> Codex
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list) or (isinstance(parsed, dict) and parsed.get("type") not in {"thread.started", "turn.started", "turn.completed"}):
            return _inspect_codebuddy_json(raw, allowed_paths=allowed_paths, audit_index_path=audit_index_path)
    except json.JSONDecodeError:
        pass
    return _inspect_codex_jsonl(raw, allowed_paths=allowed_paths, audit_index_path=audit_index_path)


def parse_turn(stdout: str, *, output_mode: str = "auto_json_to_blockers") -> tuple[str, str, dict[str, int]]:
    text, thread, usage, _ = inspect_turn(stdout, output_mode=output_mode)
    return text, thread, usage


def validate(text: str, index: dict[str, Any]) -> dict[str, int]:
    lines = text.splitlines()
    if not lines or not re.fullmatch(r"(?:APPROVED:|CHANGES_REQUESTED \(P[01]\):)\s*\S.*", lines[0]):
        raise ValueError("Invalid verdict")
    if text.count("```") % 2 or re.search(r"APPROVED:|CHANGES_REQUESTED|STATUS:\s*(?:PASS|FAIL)", lines[0].split(":", 1)[1], re.I):
        raise ValueError("Contradictory verdict")
    if text in {"CHANGES_REQUESTED (P1): 清单不可读", "CHANGES_REQUESTED (P1): INDEX_UNREADABLE"}:
        return {"required": len(index["checks"]), "reported": 0, "passed": 0}
    results = {}
    ref_paths = set(index.get("reference_files", {}))
    for line in lines[1:]:
        if not line.strip():
            continue
        fields = [field.strip() for field in line.split("|")]
        if len(fields) != 6 or not all(fields) or not fields[0].startswith("- "):
            raise ValueError("Expected six fields per finding")
        key = fields[0][2:].strip()
        if key in results or key not in index["checks"] or fields[1] not in {"PASS", "FAIL"}:
            raise ValueError("Invalid or duplicate check ID")
        if fields[1] == "PASS":
            cited = _extract_evidence_path(fields[2])
            if cited in ref_paths or cited not in index["files"]:
                raise ValueError(f"PASS evidence must cite current indexed file: {cited}")
        results[key] = fields[1]
    if set(results) != set(index["checks"]) or lines[0].startswith("APPROVED:") != ("FAIL" not in results.values()):
        raise ValueError("Incomplete checks or contradictory verdict")
    return {"required": len(index["checks"]), "reported": len(results), "passed": list(results.values()).count("PASS")}


def finish(root: Path, directory: Path, meta: dict[str, Any], stdout: str, *, latency_ms: int) -> tuple[str, dict[str, Any]]:
    path = checked_path(root, meta["audit_index"])
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != meta["index_sha256"]:
        raise ValueError("Audit index changed")
    index = json.loads(data)
    state = json.loads(checked_path(root, "decisions/task_state.json").read_text("utf-8"))
    if state["tasks"][index["task_id"]]["revision"] != index["revision"]:
        raise ValueError("Revision changed during audit")
    if snapshot(root, list(index["files"])) != index["files"]:
        raise ValueError("Evidence changed during audit")
    refs = index.get("reference_files", {})
    if refs and snapshot(root, list(refs)) != refs:
        raise ValueError("Reference evidence changed during audit")

    output_mode = str(meta.get("output_mode", "auto_json_to_blockers"))
    text, thread, usage, diag = inspect_turn(
        stdout,
        allowed_paths=set(index["files"]),
        audit_index_path=meta["audit_index"],
        output_mode=output_mode,
    )
    coverage = validate(text, index)
    if text not in {"CHANGES_REQUESTED (P1): 清单不可读", "CHANGES_REQUESTED (P1): INDEX_UNREADABLE"} and diag["read_evidence_calls"] < 1:
        raise ValueError("No successful read-only tool evidence for indexed files")

    total = usage["input_tokens"]
    cached = usage["cached_input_tokens"]
    telemetry = {
        "thread_id": thread,
        "is_resume": False,
        "is_warm_round": False,
        "cache_hit_warning": False,
        "coverage": coverage,
        "latency_ms": latency_ms,
        "input_tokens": total,
        "cached_input_tokens": cached,
        "uncached_input_tokens": total - cached,
        "round_cache_hit_pct": round(100 * cached / total, 2) if total else None,
        **diag,
    }
    (directory / "checker.cache_telemetry.json").write_text(json.dumps(telemetry, indent=2) + "\n", encoding="utf-8")
    for target in (directory / "review_blockers.md", root / "review_loop/review_blockers.md"):
        checked_path(root, target.relative_to(root).as_posix()).write_text(text + "\n", encoding="utf-8")
    return text.splitlines()[0], telemetry
