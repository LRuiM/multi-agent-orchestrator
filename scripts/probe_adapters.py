#!/usr/bin/env python3
"""
模型适配器隔离探活与配置封签工具（纯 Python 标准库，支持 python -I，严禁携带业务输入）

用法:
  1. 封签人工模型选择配置（自动回写规范 config_sha256）:
     python -I probe_adapters.py --seal-selection contracts/model_selection_config.json

  2. 对选定适配器执行无业务输入隔离探活:
     python -I probe_adapters.py --root . \
         --pool contracts/model_adapter_pool.json \
         --selection contracts/model_selection_config.json \
         --out _orch/04_audit/probe_report.json
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


def _load_pt() -> Any:
    module_path = Path(__file__).resolve().with_name("prompt_transport.py")
    spec = importlib.util.spec_from_file_location("prompt_transport", module_path)
    if not spec or not spec.loader:
        raise SystemExit(f"HALT: cannot load sibling module {module_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


PT = _load_pt()
PROBE_PROMPT = "Reply with exactly: PROBE_OK"


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def seal_selection_file(path: Path) -> int:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    digest = PT.canonical_model_selection_sha256(data)
    data["config_sha256"] = digest
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"SEALED {path}")
    print(f"config_sha256={digest}")
    return 0


def _classify_error(exit_code: int, stdout: str, stderr: str) -> str:
    if exit_code == 0:
        return "none"
    combined = (stdout + "\n" + stderr).lower()
    if exit_code == 124:
        return "timeout"
    if exit_code == 127:
        return "not_found"
    if any(tok in combined for tok in ("authentication", "unauthorized", "login", "api key", "not logged in", "401")):
        return "auth_required"
    if any(tok in combined for tok in ("quota", "rate limit", "429")):
        return "quota_or_rate_limit"
    return "cli_error"


def _probe_single_adapter(
    candidate: dict[str, Any],
    *,
    root: Path,
    timeout: int,
    dry_resolve_only: bool,
    probe_revision: int,
) -> dict[str, Any]:
    adapter_id = str(candidate.get("adapter_id", "<unknown>"))
    transport = str(candidate.get("transport", "direct_cli"))
    started_at = now_utc()
    t0 = time.perf_counter_ns()

    if transport == "agy_native_subagent":
        return {
            "adapter_id": adapter_id,
            "probe_revision": probe_revision,
            "started_at": started_at,
            "finished_at": now_utc(),
            "exit_status": 0,
            "latency_ms": 0,
            "capability_summary": "native host subagent (no external CLI child launched)",
            "error_class": "none",
            "route_trace": "host -> native-subagent",
            "resolved_launcher": "host_native",
            "resolved_command": [],
            "passed": True,
        }

    raw_cmd = [str(x) for x in (candidate.get("command") or [])]
    env_cfg = {k: v for k, v in (candidate.get("env") or {}).items() if v and not str(v).startswith("<")}
    if not raw_cmd:
        return {
            "adapter_id": adapter_id,
            "probe_revision": probe_revision,
            "started_at": started_at,
            "finished_at": now_utc(),
            "exit_status": 2,
            "latency_ms": 0,
            "capability_summary": "missing command template",
            "error_class": "config_error",
            "route_trace": "halted: empty command",
            "resolved_launcher": "",
            "resolved_command": [],
            "passed": False,
        }

    # Block unresolved placeholders before launching anything
    unresolved = [tok for tok in raw_cmd if tok.startswith("<") and tok.endswith(">")]
    if unresolved:
        return {
            "adapter_id": adapter_id,
            "probe_revision": probe_revision,
            "started_at": started_at,
            "finished_at": now_utc(),
            "exit_status": 2,
            "latency_ms": 0,
            "capability_summary": f"unresolved command placeholders: {', '.join(unresolved)}",
            "error_class": "config_error",
            "route_trace": "halted: unresolved placeholder",
            "resolved_launcher": "",
            "resolved_command": raw_cmd,
            "passed": False,
        }

    try:
        PT.reject_proxy_chain(raw_cmd, env_cfg)
        resolved_exec = PT.resolve_executable_command(raw_cmd, python_exe=sys.executable)
        PT.reject_proxy_chain(resolved_exec, env_cfg)
        req_transport = str(candidate.get("prompt_transport", "stdin" if raw_cmd[-1] == "-" else "arg"))
        eff_transport, final_cmd = PT.resolve_prompt_transport(resolved_exec, PROBE_PROMPT, req_transport)
    except (SystemExit, ValueError) as exc:
        return {
            "adapter_id": adapter_id,
            "probe_revision": probe_revision,
            "started_at": started_at,
            "finished_at": now_utc(),
            "exit_status": 2,
            "latency_ms": (time.perf_counter_ns() - t0) // 1_000_000,
            "capability_summary": str(exc),
            "error_class": "route_or_launcher_blocked",
            "route_trace": f"halted: {exc}",
            "resolved_launcher": raw_cmd[0],
            "resolved_command": raw_cmd,
            "passed": False,
        }

    launcher = final_cmd[0]
    route_trace = f"probe-scheduler -> direct-cli({Path(launcher).name}) [transport={eff_transport}]"
    if dry_resolve_only:
        return {
            "adapter_id": adapter_id,
            "probe_revision": probe_revision,
            "started_at": started_at,
            "finished_at": now_utc(),
            "exit_status": 0,
            "latency_ms": (time.perf_counter_ns() - t0) // 1_000_000,
            "capability_summary": f"dry-resolve only: launcher={launcher}",
            "error_class": "none",
            "route_trace": route_trace,
            "resolved_launcher": launcher,
            "resolved_command": final_cmd,
            "passed": True,
        }

    proc_env = PT.build_safe_subprocess_env(env_cfg)
    kwargs: dict[str, Any] = {
        "cwd": root,
        "env": proc_env,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "capture_output": True,
        "check": False,
        "timeout": timeout,
    }
    if eff_transport == "stdin":
        kwargs["input"] = PROBE_PROMPT
    else:
        kwargs["stdin"] = subprocess.DEVNULL

    try:
        completed = subprocess.run(final_cmd, **kwargs)
        exit_status = completed.returncode
        stdout_text = completed.stdout or ""
        stderr_text = completed.stderr or ""
    except subprocess.TimeoutExpired:
        exit_status = 124
        stdout_text = ""
        stderr_text = f"TIMEOUT after {timeout}s"
    except OSError as exc:
        exit_status = 127
        stdout_text = ""
        stderr_text = str(exc)

    latency_ms = (time.perf_counter_ns() - t0) // 1_000_000
    err_class = _classify_error(exit_status, stdout_text, stderr_text)
    has_probe_ok = "PROBE_OK" in stdout_text
    passed = exit_status == 0 and has_probe_ok
    if exit_status == 0 and not has_probe_ok:
        err_class = "unexpected_probe_output"
    summary = (
        f"PROBE_OK verified via {Path(launcher).name}"
        if passed
        else (stderr_text.strip() or stdout_text.strip() or f"exit={exit_status}")[:240]
    )
    return {
        "adapter_id": adapter_id,
        "probe_revision": probe_revision,
        "started_at": started_at,
        "finished_at": now_utc(),
        "exit_status": exit_status,
        "latency_ms": latency_ms,
        "capability_summary": summary,
        "error_class": err_class,
        "route_trace": route_trace,
        "resolved_launcher": launcher,
        "resolved_command": [tok if tok != PROBE_PROMPT else "<PROBE_PROMPT>" for tok in final_cmd],
        "passed": passed,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="无业务输入模型适配器隔离探活与选择配置封签工具")
    parser.add_argument("--seal-selection", help="计算并回写 model_selection_config.json 的规范 config_sha256")
    parser.add_argument("--root", default=".", help="项目根目录")
    parser.add_argument("--pool", default="contracts/model_adapter_pool.json", help="候选适配器池 JSON 相对路径")
    parser.add_argument("--selection", help="人工审批后的 model_selection_config.json 相对路径（仅探活已启用子集）")
    parser.add_argument("--adapter", action="append", default=[], help="显式指定要探活的 adapter_id（可重复）")
    parser.add_argument("--out", default="_orch/04_audit/probe_report.json", help="探活报告输出相对路径")
    parser.add_argument("--timeout", type=int, default=60, help="单个适配器探活超时（秒）")
    parser.add_argument("--probe-revision", type=int, default=1, help="探活版本号")
    parser.add_argument("--dry-resolve-only", action="store_true", help="仅解析启动器与路由校验，不实际执行模型调用")
    args = parser.parse_args()

    if args.seal_selection:
        return seal_selection_file(Path(args.seal_selection).resolve())

    root = Path(args.root).resolve()
    pool_path = PT.resolve_controlled_path(root, args.pool, label="pool", must_exist=True)
    pool = json.loads(pool_path.read_text(encoding="utf-8-sig"))
    candidates = {c["adapter_id"]: c for c in pool.get("candidates", []) if isinstance(c, dict) and c.get("adapter_id")}

    selected_ids: list[str] = []
    selection_sha = ""
    if args.selection:
        sel_path = PT.resolve_controlled_path(root, args.selection, label="selection", must_exist=True)
        selection = json.loads(sel_path.read_text(encoding="utf-8-sig"))
        recorded_sha = str(selection.get("config_sha256", "")).strip()
        computed_sha = PT.canonical_model_selection_sha256(selection)
        if not recorded_sha or recorded_sha != computed_sha:
            print(f"HALT: selection config_sha256 mismatch (recorded={recorded_sha}, computed={computed_sha})")
            return 2
        selection_sha = recorded_sha
        selected_ids = list(selection.get("enabled_adapter_ids") or [])
    if args.adapter:
        selected_ids = list(args.adapter)
    if not selected_ids:
        print("HALT: specify --selection or --adapter <id> (registered candidates are never probed/enabled by default)")
        return 2

    missing = [aid for aid in selected_ids if aid not in candidates]
    if missing:
        print(f"HALT: unknown adapter_id(s): {', '.join(missing)}")
        return 2

    results = [
        _probe_single_adapter(
            candidates[aid],
            root=root,
            timeout=args.timeout,
            dry_resolve_only=args.dry_resolve_only,
            probe_revision=args.probe_revision,
        )
        for aid in selected_ids
    ]
    overall = "PASS" if all(r["passed"] for r in results) else "FAIL"
    report = {
        "schema": "adapter-probe-report/v1",
        "generated_at": now_utc(),
        "business_input_allowed": False,
        "probe_prompt": PROBE_PROMPT,
        "dry_resolve_only": bool(args.dry_resolve_only),
        "selection_config_sha256": selection_sha or None,
        "overall_status": overall,
        "results": results,
    }
    out_path = PT.resolve_controlled_path(root, args.out, label="out", must_exist=False)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    out_path.write_text(raw, encoding="utf-8", newline="\n")
    report_sha = hashlib.sha256(out_path.read_bytes()).hexdigest()

    print(f"PROBE_OVERALL: {overall}")
    for r in results:
        print(f"  - {r['adapter_id']} | passed={r['passed']} | exit={r['exit_status']} | latency_ms={r['latency_ms']} | launcher={r['resolved_launcher']} | {r['error_class']}")
    print(f"REPORT_PATH: {args.out}")
    print(f"REPORT_SHA256: {report_sha}")
    return 0 if overall == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
