from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import stat
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

if os.name == "nt":
    import msvcrt
else:
    import fcntl


# R-012: Hard command-line byte cap (well below Windows CreateProcess ~32 KiB limit)
HARD_MAX_ARG_PROMPT_BYTES = 4096
DEFAULT_MAX_ARG_PROMPT_BYTES = HARD_MAX_ARG_PROMPT_BYTES

# R-018: Hard thin prompt & bounded minimal-index ceilings
HARD_MAX_THIN_PROMPT_BYTES = 1024
DEFAULT_THIN_PROMPT_MAX_BYTES = HARD_MAX_THIN_PROMPT_BYTES
HARD_MAX_MINIMAL_INDEX_BYTES = 4096
DEFAULT_MAX_MINIMAL_INDEX_BYTES = HARD_MAX_MINIMAL_INDEX_BYTES
MINIMAL_INDEX_MARKER = "=== [MINIMAL_REQUIRED_INDEX] ==="

RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

FORBIDDEN_ROUTE_TOKENS = (
    "agycli",
    "codex->agycli",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)

FORBIDDEN_PROXY_FLAGS = (
    "--proxy",
    "--http-proxy",
    "--https-proxy",
    "--all-proxy",
    "--socks-proxy",
    "-x",
)

FORBIDDEN_PROXY_ENV_KEYS = (
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "curl_proxy",
    "grpc_proxy",
)

FORBIDDEN_CONTEXT_DUMP_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"(?i)FULL_DOCUMENT_DUMP", "full document dump marker detected"),
    (r"(?i)ORCHESTRATOR_TRANSCRIPT", "orchestrator transcript dump detected"),
    (r"(?m)^=== \[L1: STATIC_PREFIX\] ===$", "audit bundle layer marker must not be dumped into blind thin prompt"),
    (r"(?m)^=== FILE:\s+", "inline multi-file payload dump is forbidden in blind thin prompt"),
    (r"主控完整对话历史|主调度思考草稿|全量背景文档原文", "orchestrator context dump phrasing detected"),
)

BUILTIN_PRIOR_SPOILING_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"主控建议采用|推荐方案为|既定结论为|先验项目清单", "prior-answer anchoring phrase detected"),
    (r"(?i)pre[-_\s]?decided\s+(?:solution|conclusion|stack)|recommended\s+answer\s*:", "prior-answer anchoring phrase detected"),
    (r"(?i)(?:采用|使用|选择|基于)\s*[A-Za-z0-9_+#.]+\s*\+\s*[A-Za-z0-9_+#.]+", "concrete tech-stack prescription detected"),
    (r"(?i)\b(?:fastapi|django|flask|sqlite|postgres(?:ql)?|mysql|mongodb|redis|requests|axios|react|vue|angular|nextjs)\b", "concrete library/framework prescription detected"),
)

ALLOWED_THIN_PROMPT_FIELDS = frozenset({
    "agent_id",
    "output_path",
    "objective",
    "dimensions",
    "out_of_scope",
    "path_pointers",
    "agent_fs_capability",
    "blind_dir",
    "minimal_index",
    "forbidden_prior_terms",
    "max_prompt_bytes",
    "max_minimal_index_bytes",
})

CODEX_GLOBAL_VALUE_FLAGS = frozenset({
    "-c", "--config", "-m", "--model", "-p", "--profile", "-C", "--cd",
    "-a", "--ask-for-approval", "-s", "--sandbox", "--add-dir",
})


@dataclass(frozen=True)
class ThinPromptResult:
    prompt: str
    agent_id: str
    agent_fs_capability: str
    base_prompt_bytes: int
    minimal_index_bytes: int
    total_prompt_bytes: int
    max_prompt_bytes: int
    within_budget: bool
    path_pointers: list[str]

    def to_manifest(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "agent_fs_capability": self.agent_fs_capability,
            "base_prompt_bytes": self.base_prompt_bytes,
            "minimal_index_bytes": self.minimal_index_bytes,
            "total_prompt_bytes": self.total_prompt_bytes,
            "max_prompt_bytes": self.max_prompt_bytes,
            "within_budget": self.within_budget,
            "path_pointers": list(self.path_pointers),
        }


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & reparse)


def validate_run_id(run_id: str) -> str:
    raw = str(run_id or "").strip()
    if not raw or not RUN_ID_RE.match(raw) or ".." in raw:
        raise ValueError(
            f"HALT: invalid --run-id '{run_id}'; must match {RUN_ID_RE.pattern} without path separators or '..'"
        )
    return raw


def _is_forbidden_role_read_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./").lower()
    return (
        norm.startswith((".git/", ".codex/", ".agents/", "review_loop/runs/", "review_loop/config.local.json", ".snapshots/review_"))
        or norm in {"review_loop/state.json", "review_loop/review_blockers.md", "decisions/task_state.json"}
    )


def resolve_controlled_path(root: Path, rel_path: str, *, label: str = "controlled path", must_exist: bool = True) -> Path:
    """Resolve a workspace-relative path strictly inside root, blocking absolute paths, '..', and symlink/reparse escapes."""
    raw = str(rel_path or "").strip()
    if not raw or "\x00" in raw or ":" in raw:
        raise ValueError(f"HALT: invalid {label}: {rel_path}")
    norm = raw.replace("\\", "/")
    if norm.startswith(("/", "~")):
        raise ValueError(f"HALT: {label} must be workspace-relative: {rel_path}")
    parts = PurePosixPath(norm).parts
    if not parts or any(p in ("", ".", "..") or p != p.strip() or p.endswith(".") for p in parts):
        raise ValueError(f"HALT: invalid path component in {label}: {rel_path}")

    root_resolved = root.resolve()
    cur = root
    for part in parts:
        cur = cur / part
        if _is_reparse_or_symlink(cur):
            raise ValueError(f"HALT: {label} symlink/reparse point prohibited: {rel_path}")
    resolved = cur.resolve()
    try:
        resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"HALT: {label} resolves outside controlled root: {rel_path}") from exc
    if must_exist and not resolved.is_file():
        raise FileNotFoundError(f"{label} not found: {rel_path}")
    return resolved


def reject_proxy_chain(command: list[str], env: dict[str, str] | None = None) -> None:
    """Enforce zero-proxy / zero-agycli routing policy on command tokens, proxy flags, and env."""
    joined_low = " ".join(str(t) for t in command).lower()
    for tok in command:
        low = str(tok).lower().strip()
        if any(bad in low for bad in FORBIDDEN_ROUTE_TOKENS):
            raise SystemExit("HALT: forbidden proxy or nested agycli route")
        if low in FORBIDDEN_PROXY_FLAGS or any(low.startswith(flag + "=") for flag in FORBIDDEN_PROXY_FLAGS):
            raise SystemExit(f"HALT: forbidden proxy flag '{tok}'")
        if re.search(r"(?:^|[=:])(?:socks5?h?|http|https)://", low) and "proxy" in joined_low:
            raise SystemExit("HALT: forbidden proxy URL in command")
        if re.match(r"^[a-z_]*proxy=", low):
            raise SystemExit(f"HALT: forbidden proxy assignment '{tok}'")
    if env:
        for key, value in env.items():
            k_low = str(key).lower()
            v_low = str(value).lower()
            if k_low in FORBIDDEN_PROXY_ENV_KEYS and v_low.strip():
                raise SystemExit(f"HALT: forbidden proxy environment variable {key}")
            if any(tok in v_low for tok in ("agycli", "codex->agycli")):
                raise SystemExit(f"HALT: forbidden agycli route in env {key}")


def unwrap_windows_shim(shim_path: Path) -> list[str] | None:
    """Inspect a Windows npm .cmd/.bat shim and unwrap it to a direct [node, script.js] or [native.exe] launcher."""
    if not shim_path.is_file() or shim_path.suffix.lower() not in {".cmd", ".bat"}:
        return None
    try:
        content = shim_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    shim_dir = shim_path.parent
    # Pattern 1: npm node shim referencing "%dp0%\...\*.js" or "%~dp0\...\*.js"
    js_matches = re.findall(r'"?(?:%~?dp0[\\/]+)?([^"\r\n]+\.(?:m?c?js))"?', content, flags=re.IGNORECASE)
    for rel_js in js_matches:
        candidate = (shim_dir / rel_js.replace("\\", "/")).resolve()
        if candidate.is_file():
            node_exe = shutil.which("node")
            if node_exe:
                return [node_exe, str(candidate)]
    # Pattern 2: wrapper pointing to a native .exe inside shim_dir / node_modules
    exe_matches = re.findall(r'"?(?:%~?dp0[\\/]+)?([^"\r\n]+\.exe)"?', content, flags=re.IGNORECASE)
    for rel_exe in exe_matches:
        if Path(rel_exe).name.lower() in {"node.exe", "cmd.exe", "powershell.exe", "pwsh.exe"}:
            continue
        candidate = (shim_dir / rel_exe.replace("\\", "/")).resolve()
        if candidate.is_file():
            return [str(candidate)]
    return None


def resolve_executable_command(command: list[str], *, python_exe: str | None = None) -> list[str]:
    """Resolve executable on PATH and transparently unwrap Windows .cmd/.bat npm shims to direct launchers."""
    if not command:
        raise SystemExit("HALT: empty command")
    executable = command[0]
    if executable == "python":
        return [python_exe or shutil.which("python") or "python", *command[1:]]
    resolved = shutil.which(executable)
    target = Path(resolved) if resolved else Path(executable)
    if target.suffix.lower() in {".cmd", ".bat"}:
        unwrapped = unwrap_windows_shim(target)
        if unwrapped:
            return [*unwrapped, *command[1:]]
    if resolved:
        return [resolved, *command[1:]]
    return list(command)


def find_codex_exec_index(command: list[str]) -> int | None:
    if not command:
        return None
    exe_name = Path(command[0]).name.lower()
    is_codex_bin = "codex" in exe_name
    i = 1
    while i < len(command):
        tok = command[i]
        if tok == "exec":
            return i
        if not is_codex_bin and "codex" in Path(tok).name.lower():
            is_codex_bin = True
            i += 1
            continue
        if is_codex_bin:
            if tok in CODEX_GLOBAL_VALUE_FLAGS:
                i += 2
                continue
            if tok.startswith("-"):
                i += 1
                continue
        i += 1
    return None


def is_codex_command(command: list[str]) -> bool:
    if not command:
        return False
    exe_name = Path(command[0]).name.lower()
    has_codex = "codex" in exe_name or any("codex" in Path(t).name.lower() for t in command[:3])
    return has_codex and find_codex_exec_index(command) is not None


def is_codebuddy_command(command: list[str]) -> bool:
    if not command:
        return False
    return any("codebuddy" in Path(t).name.lower() for t in command[:3])


def extract_models(command: list[str]) -> list[str]:
    models: list[str] = []
    i = 0
    while i < len(command):
        tok = command[i]
        if tok in {"-m", "--model"}:
            if i + 1 < len(command):
                models.append(command[i + 1])
                i += 2
                continue
            models.append("")
        elif tok.startswith(("--model=", "-m=")):
            models.append(tok.split("=", 1)[1])
        i += 1
    return models


def command_enforces_read_only(command: list[str]) -> bool:
    """Semantic check that a CLI command enforces read-only mode without bypass flags."""
    if any(tok in {"--dangerously-bypass-approvals-and-sandbox", "--full-auto", "--approve-for-me", "workspace-write", "danger-full-access"} for tok in command):
        return False
    if is_codebuddy_command(command):
        # CodeBuddy read-only: either explicit --tools "" or read-only tool subset, no --dangerously-skip-permissions with write tools
        if "--dangerously-skip-permissions" in command:
            # Allowed only when write tools are explicitly disabled via --tools "" or read-only tool allowlist
            for idx, tok in enumerate(command):
                if tok == "--tools" and idx + 1 < len(command):
                    tools_val = command[idx + 1].strip()
                    if tools_val == "":
                        return True
                    allowed = {t.strip().lower() for t in tools_val.split(",") if t.strip()}
                    write_tools = {"edit", "write", "multiedit", "notebookedit", "bash", "shell", "powershell"}
                    return not (allowed & write_tools)
            return False
        return True
    seen_read_only = False
    i = 0
    while i < len(command):
        tok = command[i]
        if tok in {"--sandbox", "-s"}:
            if i + 1 >= len(command) or command[i + 1] != "read-only":
                return False
            seen_read_only = True
            i += 2
            continue
        if tok.startswith(("--sandbox=", "-s=")):
            if tok.split("=", 1)[1] != "read-only":
                return False
            seen_read_only = True
        elif tok in {"-c", "--config"} and i + 1 < len(command):
            m = re.match(r'^sandbox_mode\s*=\s*"?([^"]+)"?$', command[i + 1].strip())
            if m:
                if m.group(1) != "read-only":
                    return False
                seen_read_only = True
            i += 2
            continue
        elif tok.startswith("--config="):
            m = re.match(r'^sandbox_mode\s*=\s*"?([^"]+)"?$', tok.split("=", 1)[1].strip())
            if m:
                if m.group(1) != "read-only":
                    return False
                seen_read_only = True
        i += 1
    return seen_read_only


def canonical_model_selection_sha256(obj: dict[str, Any]) -> str:
    clone = dict(obj)
    clone["config_sha256"] = ""
    raw = json.dumps(clone, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def validate_runtime_governance(
    config: dict[str, Any],
    *,
    root: Path,
    skip_worker: bool,
    resolve_exec_fn: Any = None,
) -> dict[str, Any]:
    """Verify approval digest, accepted probe gate, role/adapter authorization, and direct launcher."""
    mode = str(config.get("governance_mode", "enforced")).strip().lower()
    if mode not in {"enforced", "advisory"}:
        raise ValueError(f"HALT: invalid governance_mode '{mode}' (expected enforced or advisory)")
    if mode == "advisory":
        return {"governance_mode": "advisory"}

    sel_rel = str(config.get("model_selection_file", "contracts/model_selection_config.json")).strip()
    sel_path = resolve_controlled_path(root, sel_rel, label="model_selection_file", must_exist=True)
    selection = json.loads(sel_path.read_text(encoding="utf-8-sig"))

    recorded_sha = str(selection.get("config_sha256", "")).strip()
    computed_sha = canonical_model_selection_sha256(selection)
    if not recorded_sha or recorded_sha != computed_sha:
        raise ValueError(
            f"HALT: model_selection_config canonical config_sha256 mismatch (recorded={recorded_sha}, computed={computed_sha})"
        )
    cfg_sha = str(config.get("model_selection_config_sha256", "")).strip()
    if cfg_sha and cfg_sha != recorded_sha:
        raise ValueError(f"HALT: run_loop config model_selection_config_sha256 mismatch ({cfg_sha} != {recorded_sha})")

    spec_path = resolve_controlled_path(root, "decisions/active_spec.json", label="active_spec", must_exist=True)
    spec = json.loads(spec_path.read_text(encoding="utf-8-sig"))
    hca = spec.get("human_config_approval") or {}
    spec_sha = str(hca.get("model_selection_config_sha256", "")).strip()
    if spec_sha and spec_sha != recorded_sha:
        raise ValueError(f"HALT: active_spec approval digest mismatch ({spec_sha} != {recorded_sha})")

    probe = spec.get("adapter_probe") or {}
    if probe.get("overall_status") != "PASS" or not probe.get("accepted") or not hca.get("business_traffic_allowed"):
        raise ValueError("HALT: adapter probe gate not accepted or business_traffic_allowed=false in decisions/active_spec.json")
    probe_rel = str(probe.get("report_path", "")).strip()
    probe_sha = str(probe.get("report_sha256", "")).strip()
    if not probe_rel or not probe_sha:
        raise ValueError("HALT: active_spec adapter_probe missing report_path or report_sha256")
    probe_path = resolve_controlled_path(root, probe_rel, label="adapter_probe.report_path", must_exist=True)
    if _sha256_file(probe_path) != probe_sha:
        raise ValueError("HALT: accepted adapter probe report SHA-256 mismatch")

    enabled = set(selection.get("enabled_adapter_ids") or [])
    assignments = selection.get("role_assignments") or {}

    worker_assign = assignments.get("worker") or {}
    if not skip_worker:
        if worker_assign.get("transport") == "agy_native_subagent":
            raise ValueError(
                f"HALT: approved worker '{worker_assign.get('adapter_id')}' uses agy_native_subagent; "
                "dispatch via host control plane and invoke run_loop.py with --skip-worker"
            )
        w_cfg = config.get("worker") or {}
        w_id = str(w_cfg.get("adapter_id", "")).strip()
        if not w_id or w_id not in enabled or w_id != str(worker_assign.get("adapter_id", "")).strip():
            raise ValueError(
                f"HALT: worker adapter '{w_id or '<missing>'}' is not approved for worker role (approved={worker_assign.get('adapter_id')})"
            )

    c_cfg = config.get("checker") or {}
    checker_assign = assignments.get("checker") or {}
    c_id = str(c_cfg.get("adapter_id", "")).strip()
    if not c_id or c_id not in enabled or c_id != str(checker_assign.get("adapter_id", "")).strip():
        raise ValueError(
            f"HALT: checker adapter '{c_id or '<missing>'}' is not approved for checker role (approved={checker_assign.get('adapter_id')})"
        )

    fs_capability = checker_assign.get("agent_fs_capability", "readable")
    if fs_capability != "readable":
        raise ValueError("HALT: independent checker requires approved agent_fs_capability=readable")

    checker_cmd = [str(x) for x in (c_cfg.get("command") or [])]
    if not checker_cmd:
        raise ValueError("HALT: checker command is empty")
    resolved_cmd = resolve_exec_fn(checker_cmd) if callable(resolve_exec_fn) else checker_cmd
    reject_proxy_chain(checker_cmd, c_cfg.get("env") or {})
    reject_proxy_chain(resolved_cmd, c_cfg.get("env") or {})

    expected_launcher = str(checker_assign.get("launcher", "")).strip()
    if expected_launcher and not expected_launcher.startswith("<"):
        if Path(resolved_cmd[0]).resolve() != Path(expected_launcher).resolve():
            raise ValueError(
                f"HALT: checker launcher '{resolved_cmd[0]}' does not match approved launcher '{expected_launcher}'"
            )

    approved_model = str(checker_assign.get("model", "")).strip()
    if approved_model and not approved_model.startswith("<"):
        if extract_models(resolved_cmd) != [approved_model]:
            raise ValueError("HALT: checker model differs from approved model or has conflicting model flags")

    if checker_assign.get("read_only") and not command_enforces_read_only(resolved_cmd):
        raise ValueError("HALT: approved read-only checker command must enforce read-only sandbox without conflicts")

    req_pt = str(checker_assign.get("prompt_transport", "")).strip()
    cfg_pt = str(c_cfg.get("prompt_transport", "")).strip()
    if req_pt and cfg_pt != req_pt:
        raise ValueError(f"HALT: checker prompt_transport '{cfg_pt}' conflicts with approved '{req_pt}'")

    return {
        "governance_mode": "enforced",
        "model_selection_config_sha256": recorded_sha,
        "probe_report_sha256": probe_sha,
        "approved_worker": worker_assign.get("adapter_id"),
        "approved_checker": c_id,
    }


def resolve_prompt_transport(
    command: list[str],
    prompt: str,
    requested_transport: str = "arg",
    max_arg_bytes: int = DEFAULT_MAX_ARG_PROMPT_BYTES,
) -> tuple[str, list[str]]:
    """Resolve and validate R-012 prompt transport ('arg', 'stdin', or 'auto') with hard 4096B arg cap."""
    if requested_transport not in {"arg", "stdin", "auto"}:
        raise ValueError(f"HALT: unsupported prompt transport {requested_transport}")
    if max_arg_bytes <= 0 or max_arg_bytes > HARD_MAX_ARG_PROMPT_BYTES:
        raise ValueError(f"HALT: R-012 max_arg_bytes={max_arg_bytes} out of bounds (1..{HARD_MAX_ARG_PROMPT_BYTES})")

    prompt_bytes = len(prompt.encode("utf-8"))
    effective = ("stdin" if prompt_bytes > max_arg_bytes else "arg") if requested_transport == "auto" else requested_transport

    if effective == "arg" and prompt_bytes > max_arg_bytes:
        raise ValueError(
            f"HALT: R-012 prompt_bytes={prompt_bytes} exceeds max_arg_bytes={max_arg_bytes}; switch prompt_transport to 'stdin'"
        )

    if effective == "stdin":
        if command and command[0].lower().endswith((".cmd", ".bat")):
            raise ValueError(
                f"HALT: stdin prompt transport cannot use unresolved .cmd/.bat launcher '{command[0]}'; "
                "use the direct .exe or ['node', '<cli.js>'] path (run probe_adapters.py to inspect resolved launcher)"
            )
        cleaned = [token for token in command if token != "{prompt}"]
        if is_codex_command(cleaned) and (not cleaned or cleaned[-1] != "-"):
            cleaned.append("-")
        return effective, cleaned

    cleaned = [token for token in command if token != "-"] if is_codex_command(command) else list(command)
    if "{prompt}" in cleaned:
        return effective, [prompt if token == "{prompt}" else token for token in cleaned]
    return effective, [*cleaned, prompt]


def _validate_path_pointer(pointer: str, *, root: Path | None, strict: bool) -> list[str]:
    errs: list[str] = []
    clean = str(pointer or "").strip()
    if not clean:
        return ["R-018 path_pointer cannot be empty"]
    if strict and ("<" in clean or ">" in clean):
        return [f"R-018 path_pointer contains unresolved placeholder: {clean}"]
    if any(ch in clean for ch in ("\n", "\r", "\x00")):
        return [f"R-018 path_pointer contains illegal control char: {clean}"]
    if root is not None:
        try:
            resolve_controlled_path(root, clean, label="R-018 path_pointer", must_exist=strict)
        except (ValueError, FileNotFoundError) as exc:
            errs.append(f"R-018 invalid path_pointer '{clean}': {exc}")
    else:
        if ".." in PurePosixPath(clean.replace("\\", "/")).parts:
            errs.append(f"R-018 path_pointer forbids parent traversal '..': {clean}")
    return errs


def validate_thin_prompt(
    prompt_text: str,
    *,
    agent_fs_capability: str = "readable",
    max_prompt_bytes: int = DEFAULT_THIN_PROMPT_MAX_BYTES,
    max_minimal_index_bytes: int = DEFAULT_MAX_MINIMAL_INDEX_BYTES,
    forbidden_prior_terms: list[str] | None = None,
    has_minimal_index: bool = False,
) -> tuple[bool, list[str]]:
    """Validate R-018 constraints on exact transmitted UTF-8 bytes."""
    errors: list[str] = []
    if agent_fs_capability not in {"readable", "sandbox_no_fs"}:
        return False, [f"R-018 invalid agent_fs_capability: {agent_fs_capability}"]
    if max_prompt_bytes <= 0 or max_prompt_bytes > HARD_MAX_THIN_PROMPT_BYTES:
        return False, [f"R-018 max_prompt_bytes={max_prompt_bytes} exceeds hard limit {HARD_MAX_THIN_PROMPT_BYTES}"]
    if max_minimal_index_bytes <= 0 or max_minimal_index_bytes > HARD_MAX_MINIMAL_INDEX_BYTES:
        return False, [f"R-018 max_minimal_index_bytes={max_minimal_index_bytes} exceeds hard limit {HARD_MAX_MINIMAL_INDEX_BYTES}"]

    marker_token = f"\n\n{MINIMAL_INDEX_MARKER}\n"
    marker_idx = prompt_text.find(marker_token)
    if marker_idx < 0:
        marker_idx = prompt_text.find(MINIMAL_INDEX_MARKER)
        marker_len = len(MINIMAL_INDEX_MARKER)
    else:
        marker_len = len(marker_token)
    index_present = has_minimal_index or marker_idx >= 0
    if index_present and agent_fs_capability == "readable":
        errors.append("R-018 violation: file-readable agents must receive path pointers only (minimal_index forbidden)")

    base_segment = prompt_text[:marker_idx] if marker_idx >= 0 else prompt_text
    index_segment = prompt_text[marker_idx + marker_len :] if marker_idx >= 0 else ""

    base_bytes = len(base_segment.encode("utf-8"))
    index_bytes = len(index_segment.encode("utf-8"))
    if base_bytes > max_prompt_bytes:
        errors.append(f"R-018 budget violation: thin prompt base is {base_bytes} bytes (limit {max_prompt_bytes})")
    if index_present and index_bytes > max_minimal_index_bytes:
        errors.append(f"R-018 minimal-index violation: index is {index_bytes} bytes (limit {max_minimal_index_bytes})")

    for pattern, reason in FORBIDDEN_CONTEXT_DUMP_PATTERNS:
        if re.search(pattern, prompt_text):
            errors.append(f"R-018 anti-dump violation: {reason}")
    for pattern, reason in BUILTIN_PRIOR_SPOILING_PATTERNS:
        if re.search(pattern, prompt_text):
            errors.append(f"R-018 anti-spoiling violation: {reason}")

    lower_text = prompt_text.lower()
    for term in forbidden_prior_terms or []:
        clean = str(term).strip()
        if clean and clean.lower() in lower_text:
            errors.append(f"R-018 anti-spoiling violation: forbidden prior term '{clean}' found")

    return (len(errors) == 0), errors


def build_thin_prompt(
    *,
    agent_id: str,
    output_path: str,
    objective: str,
    dimensions: list[str],
    out_of_scope: str,
    path_pointers: list[str],
    agent_fs_capability: str = "readable",
    root: Path | None = None,
    blind_dir: str | None = None,
    minimal_index: str | None = None,
    forbidden_prior_terms: list[str] | None = None,
    max_prompt_bytes: int = DEFAULT_THIN_PROMPT_MAX_BYTES,
    max_minimal_index_bytes: int = DEFAULT_MAX_MINIMAL_INDEX_BYTES,
    strict: bool = True,
) -> ThinPromptResult:
    """Build and validate an R-018 thin prompt with exact byte accounting, path isolation, and anti-spoiling."""
    if agent_fs_capability not in {"readable", "sandbox_no_fs"}:
        raise ValueError(f"R-018 invalid agent_fs_capability: {agent_fs_capability}")
    if not output_path or Path(output_path).is_absolute() or ".." in PurePosixPath(output_path.replace("\\", "/")).parts:
        raise ValueError("R-018 invalid output_path")
    if not blind_dir or not str(blind_dir).strip():
        raise ValueError("R-018 violation: blind_dir is required")

    bd_norm = str(blind_dir).replace("\\", "/").strip().strip("/")
    bd_top = bd_norm.split("/", 1)[0].lower()
    if bd_top in {"decisions", "contracts", "_tools", "review_loop", "templates", ".git", ".snapshots"}:
        raise ValueError(f"R-018 violation: blind_dir cannot target controlled directory: {blind_dir}")

    out_posix = PurePosixPath(output_path.replace("\\", "/"))
    bd_posix = PurePosixPath(bd_norm)
    if not out_posix.is_relative_to(bd_posix) or out_posix == bd_posix:
        raise ValueError("R-018 output_path outside blind_dir")

    clean_pointers = [str(p).strip() for p in path_pointers if str(p).strip()]
    for ptr in clean_pointers:
        if _is_forbidden_role_read_path(ptr):
            raise ValueError(f"R-018 violation: blind path_pointer forbidden: {ptr}")
        if PurePosixPath(ptr.replace("\\", "/")).is_relative_to(bd_posix):
            raise ValueError(f"R-018 violation: blind path_pointer cannot read inside blind_dir: {ptr}")

    if agent_fs_capability == "readable":
        if not clean_pointers:
            raise ValueError("R-018 violation: file-readable agents require explicit path_pointers")
        if minimal_index and minimal_index.strip():
            raise ValueError("R-018 violation: file-readable agents must use path_pointers only, not minimal_index")
        for ptr in clean_pointers:
            ptr_errs = _validate_path_pointer(ptr, root=root, strict=strict)
            if ptr_errs and strict:
                raise ValueError("; ".join(ptr_errs))
    else:
        for ptr in clean_pointers:
            ptr_errs = _validate_path_pointer(ptr, root=root, strict=False)
            if ptr_errs and strict:
                raise ValueError("; ".join(ptr_errs))

    if root is not None:
        target = resolve_controlled_path(root, output_path, label="R-018 output_path", must_exist=False)
        directory = resolve_controlled_path(root, blind_dir, label="R-018 blind_dir", must_exist=False)
        if not target.is_relative_to(directory) or target == directory:
            raise ValueError("R-018 output_path outside blind_dir")

    dim_str = "; ".join(str(d).strip() for d in dimensions if str(d).strip())
    pointer_lines = "\n".join(f"- {p}" for p in clean_pointers) if clean_pointers else "- (sandbox_no_fs: use minimal index below)"

    base_prompt = (
        f"独立背靠背角色: {agent_id}\n"
        f"隔离红线:\n"
        f"- 仅写入: {output_path}\n"
        f"- 禁止读取盲稿目录其他文件: {blind_dir}\n"
        f"- 禁止修改业务与受控状态文件\n"
        f"冷读路径指针(/offline-icm-harness):\n"
        f"{pointer_lines}\n"
        f"目标: {objective.strip()}\n"
        f"抽象维度: {dim_str}\n"
        f"排除: {out_of_scope.strip()}\n"
        f"输出: 独立方案与假设 H1/H2(含失败判据与替代路线)"
    )

    clean_index = _normalize_newlines(minimal_index).strip() if minimal_index else ""
    if clean_index:
        full_prompt = f"{base_prompt}\n\n{MINIMAL_INDEX_MARKER}\n{clean_index}\n"
        transmitted_base_bytes = len(base_prompt.encode("utf-8"))
        transmitted_index_bytes = len((clean_index + "\n").encode("utf-8"))
    else:
        full_prompt = base_prompt + "\n"
        transmitted_base_bytes = len(full_prompt.encode("utf-8"))
        transmitted_index_bytes = 0

    ok, errors = validate_thin_prompt(
        full_prompt,
        agent_fs_capability=agent_fs_capability,
        max_prompt_bytes=max_prompt_bytes,
        max_minimal_index_bytes=max_minimal_index_bytes,
        forbidden_prior_terms=forbidden_prior_terms,
        has_minimal_index=bool(clean_index),
    )
    if not ok and strict:
        raise ValueError("; ".join(errors))

    return ThinPromptResult(
        prompt=full_prompt,
        agent_id=agent_id,
        agent_fs_capability=agent_fs_capability,
        base_prompt_bytes=transmitted_base_bytes,
        minimal_index_bytes=transmitted_index_bytes,
        total_prompt_bytes=len(full_prompt.encode("utf-8")),
        max_prompt_bytes=max_prompt_bytes,
        within_budget=(transmitted_base_bytes <= max_prompt_bytes and transmitted_index_bytes <= max_minimal_index_bytes),
        path_pointers=clean_pointers,
    )


DEFAULT_OFFLINE_PRIVACY_ENV: dict[str, str] = {
    "PYTHONIOENCODING": "utf-8",
    "CODEX_TELEMETRY": "0",
    "DO_NOT_TRACK": "1",
}

DEFAULT_DELTA_EXCLUDES: tuple[str, ...] = (
    ".git/",
    "review_loop/runs/",
    "review_loop/state.json",
    "review_loop/live_status.json",
    "review_loop/.write.lock",
    "review_loop/review_blockers.md",
    "__pycache__/",
    ".snapshots/",
)


class WriteLockError(RuntimeError):
    """Raised when the repository-level serial write lock is held by another process."""


def build_safe_subprocess_env(overrides: dict[str, str] | None = None) -> dict[str, str]:
    """Construct child process env with offline/no-telemetry defaults without touching ~/.codex/config.toml."""
    env = os.environ.copy()
    for key, default_val in DEFAULT_OFFLINE_PRIVACY_ENV.items():
        env.setdefault(key, default_val)
    if overrides:
        for key, value in overrides.items():
            sval = str(value)
            if sval and not sval.startswith("<"):
                env[str(key)] = sval
    return env


def resolve_repo_lock_path(root: Path) -> Path:
    """Resolve a stable repo-root write lock path (preferring the enclosing .git dir if present)."""
    cur = root.resolve()
    for candidate in (cur, *cur.parents):
        git_marker = candidate / ".git"
        if git_marker.exists() and not _is_reparse_or_symlink(git_marker) and git_marker.is_dir():
            return git_marker / "mao_write.lock"
    return cur / "review_loop" / ".write.lock"


class RepoWriteLock:
    """Cross-process non-blocking exclusive write lock scoped to the Git/project root."""

    def __init__(self, root: Path, *, owner: str = "") -> None:
        self.root = root.resolve()
        self.owner = owner or f"pid-{os.getpid()}"
        self.lock_path = resolve_repo_lock_path(self.root)
        self._fp: Any = None

    def _read_holder_info(self) -> str:
        try:
            raw = self.lock_path.read_text(encoding="utf-8", errors="replace").strip()
            return raw[:240] if raw else "<unknown>"
        except OSError:
            return "<unreadable>"

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        # Open without truncation so we can safely inspect holder metadata on contention.
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR)
        fp = os.fdopen(fd, "r+b", buffering=0)
        try:
            fp.seek(0, os.SEEK_END)
            if fp.tell() == 0:
                fp.write(b" ")
                fp.flush()
            fp.seek(0)
            if os.name == "nt":
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fp.close()
            holder = self._read_holder_info()
            raise WriteLockError(
                f"HALT: repo write lock busy ({self.lock_path}); holder={holder}"
            ) from exc

        meta = json.dumps(
            {
                "pid": os.getpid(),
                "owner": self.owner,
                "root": str(self.root),
                "acquired_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        try:
            fp.seek(0)
            fp.write(meta + b"\n")
            fp.truncate()
            fp.flush()
            fp.seek(0)
        except OSError:
            pass
        self._fp = fp

    def release(self) -> None:
        if self._fp is None:
            return
        fp = self._fp
        self._fp = None
        try:
            fp.seek(0)
            if os.name == "nt":
                msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                fp.close()
            except OSError:
                pass

    def __enter__(self) -> "RepoWriteLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def _is_excluded_delta_path(rel_posix: str, exclude_prefixes: tuple[str, ...]) -> bool:
    norm = rel_posix.lstrip("./")
    parts = norm.split("/")
    if "__pycache__" in parts or ".git" in parts:
        return True
    for prefix in exclude_prefixes:
        clean = prefix.lstrip("./")
        if clean.endswith("/"):
            if norm.startswith(clean):
                return True
        elif norm == clean:
            return True
    return False


def capture_workspace_baseline(
    root: Path,
    *,
    exclude_prefixes: tuple[str, ...] = DEFAULT_DELTA_EXCLUDES,
    max_file_bytes: int = 2 * 1024 * 1024,
) -> dict[str, dict[str, Any]]:
    """Snapshot tracked & untracked files before a Worker run so dirty trees yield exact net-delta patches."""
    root_resolved = root.resolve()
    snap: dict[str, dict[str, Any]] = {}
    for dirpath, dirnames, filenames in os.walk(root_resolved):
        cur_dir = Path(dirpath)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            cand = cur_dir / d
            if _is_reparse_or_symlink(cand):
                continue
            rel_dir = cand.relative_to(root_resolved).as_posix() + "/"
            if _is_excluded_delta_path(rel_dir, exclude_prefixes):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            fpath = cur_dir / fname
            if _is_reparse_or_symlink(fpath):
                continue
            rel = fpath.relative_to(root_resolved).as_posix()
            if _is_excluded_delta_path(rel, exclude_prefixes):
                continue
            try:
                st = fpath.stat()
            except OSError:
                continue
            if st.st_size > max_file_bytes:
                h = hashlib.sha256()
                try:
                    with fpath.open("rb") as fh:
                        for chunk in iter(lambda: fh.read(65536), b""):
                            h.update(chunk)
                except OSError:
                    continue
                snap[rel] = {"sha256": h.hexdigest(), "size": st.st_size, "is_text": False, "text": None}
                continue
            try:
                raw = fpath.read_bytes()
            except OSError:
                continue
            digest = hashlib.sha256(raw).hexdigest()
            is_text = b"\x00" not in raw
            text_val: str | None = None
            if is_text:
                try:
                    text_val = raw.decode("utf-8")
                except UnicodeDecodeError:
                    is_text = False
            snap[rel] = {"sha256": digest, "size": len(raw), "is_text": is_text, "text": text_val}
    return snap


def compute_net_delta_patch(
    root: Path,
    baseline: dict[str, dict[str, Any]],
    *,
    out_patch: Path,
    out_summary: Path | None = None,
    exclude_prefixes: tuple[str, ...] = DEFAULT_DELTA_EXCLUDES,
    max_file_bytes: int = 2 * 1024 * 1024,
) -> dict[str, Any]:
    """Compute exact net-delta unified patch between pre-run baseline and post-run workspace."""
    after = capture_workspace_baseline(root, exclude_prefixes=exclude_prefixes, max_file_bytes=max_file_bytes)
    before_keys = set(baseline.keys())
    after_keys = set(after.keys())

    added = sorted(after_keys - before_keys)
    deleted = sorted(before_keys - after_keys)
    modified = sorted(k for k in (before_keys & after_keys) if baseline[k]["sha256"] != after[k]["sha256"])

    patch_chunks: list[str] = []
    lines_added = 0
    lines_removed = 0

    for rel in sorted([*added, *modified, *deleted]):
        b_ent = baseline.get(rel)
        a_ent = after.get(rel)
        if b_ent and a_ent and (not b_ent["is_text"] or not a_ent["is_text"]):
            patch_chunks.append(
                f"diff --git a/{rel} b/{rel}\n# Binary or large file modified: {rel} "
                f"({b_ent['size']}B -> {a_ent['size']}B)\n"
            )
            continue
        if not b_ent and a_ent and not a_ent["is_text"]:
            patch_chunks.append(f"diff --git a/{rel} b/{rel}\n# Binary or large file added: {rel} ({a_ent['size']}B)\n")
            continue
        if b_ent and not a_ent and not b_ent["is_text"]:
            patch_chunks.append(f"diff --git a/{rel} b/{rel}\n# Binary or large file deleted: {rel} ({b_ent['size']}B)\n")
            continue

        old_lines = (b_ent["text"] or "").splitlines(keepends=True) if b_ent else []
        new_lines = (a_ent["text"] or "").splitlines(keepends=True) if a_ent else []
        fromfile = f"a/{rel}" if b_ent else "/dev/null"
        tofile = f"b/{rel}" if a_ent else "/dev/null"
        diff_lines = list(difflib.unified_diff(old_lines, new_lines, fromfile=fromfile, tofile=tofile, n=3))
        if not diff_lines:
            continue
        patch_chunks.append(f"diff --git a/{rel} b/{rel}\n" + "".join(diff_lines))
        for line in diff_lines:
            if line.startswith("+") and not line.startswith("+++"):
                lines_added += 1
            elif line.startswith("-") and not line.startswith("---"):
                lines_removed += 1

    patch_text = "".join(patch_chunks)
    if patch_text and not patch_text.endswith("\n"):
        patch_text += "\n"
    out_patch.parent.mkdir(parents=True, exist_ok=True)
    out_patch.write_text(patch_text, encoding="utf-8", newline="\n")
    patch_bytes = out_patch.read_bytes()
    patch_sha = hashlib.sha256(patch_bytes).hexdigest()

    root_resolved = root.resolve()
    try:
        patch_rel = out_patch.resolve().relative_to(root_resolved).as_posix()
    except ValueError:
        patch_rel = out_patch.as_posix()

    summary: dict[str, Any] = {
        "schema": "net-delta-summary/v1",
        "patch_path": patch_rel,
        "patch_sha256": patch_sha,
        "patch_bytes": len(patch_bytes),
        "added": added,
        "modified": modified,
        "deleted": deleted,
        "changed_count": len(added) + len(modified) + len(deleted),
        "lines_added": lines_added,
        "lines_removed": lines_removed,
    }
    if out_summary is not None:
        out_summary.parent.mkdir(parents=True, exist_ok=True)
        out_summary.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return summary


def build_worker_prompt(role_config: dict[str, Any], *, skill_reminder_text: str, root: Path | None = None) -> tuple[str, dict[str, Any]]:
    """Build either a standard worker prompt or an R-018 structured blind-dispatch thin prompt."""
    dispatch_mode = str(role_config.get("dispatch_mode", "standard"))
    if dispatch_mode == "independent_audit":
        raise ValueError("Use audit_dispatch.prepare for independent audits")
    if dispatch_mode == "blind_dispatch":
        cmd = [str(x) for x in (role_config.get("command") or [])]
        if "resume" in cmd or role_config.get("resume_command") or role_config.get("session_resume"):
            raise ValueError("R-018 blind_dispatch must start from a clean session (resume forbidden)")
        thin_cfg = role_config.get("thin_prompt")
        if not isinstance(thin_cfg, dict):
            raise ValueError("R-018 blind_dispatch requires structured 'thin_prompt' schema")
        unknown = sorted(set(thin_cfg.keys()) - ALLOWED_THIN_PROMPT_FIELDS)
        if unknown:
            raise ValueError(f"R-018 blind_dispatch unsupported thin_prompt fields: {', '.join(unknown)}")
        res = build_thin_prompt(
            agent_id=str(thin_cfg.get("agent_id", "")),
            output_path=str(thin_cfg.get("output_path", "")),
            objective=str(thin_cfg.get("objective", "")),
            dimensions=list(thin_cfg.get("dimensions") or []),
            out_of_scope=str(thin_cfg.get("out_of_scope", "")),
            path_pointers=list(thin_cfg.get("path_pointers") or []),
            agent_fs_capability=str(thin_cfg.get("agent_fs_capability", "readable")),
            root=root,
            blind_dir=thin_cfg.get("blind_dir"),
            minimal_index=thin_cfg.get("minimal_index"),
            forbidden_prior_terms=thin_cfg.get("forbidden_prior_terms"),
            max_prompt_bytes=int(thin_cfg.get("max_prompt_bytes", DEFAULT_THIN_PROMPT_MAX_BYTES)),
            max_minimal_index_bytes=int(thin_cfg.get("max_minimal_index_bytes", DEFAULT_MAX_MINIMAL_INDEX_BYTES)),
            strict=True,
        )
        return res.prompt, {"dispatch_mode": "blind_dispatch", "thin_prompt": res.to_manifest()}

    base = str(role_config.get("prompt", "")).strip()
    if not base:
        raise ValueError("Worker prompt cannot be empty")
    full = base + "\n" + skill_reminder_text
    return full, {"dispatch_mode": dispatch_mode}
