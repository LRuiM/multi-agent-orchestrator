#!/usr/bin/env python3
"""
全隔离回归自检套件（纯 Python 标准库，支持 python -I，只在临时目录执行，绝不修改正式项目状态）
覆盖：脚手架初始化、探活与封签、Windows shim 解包、零反代/环境变量拦截、R-018 薄提示词、
Codex 语义化校验与批量读盘修复、CodeBuddy JSON 互换 Checker、治理门禁与防漂移守卫。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_OR_PROJECT_ROOT = SCRIPT_DIR.parent


def _load_mod(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if not spec or not spec.loader:
        raise SystemExit(f"DRY_RUN FAIL: cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def run_cmd(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )


def check(ok: bool, case_id: str, message: str) -> None:
    if not ok:
        raise SystemExit(f"DRY_RUN FAIL {case_id}: {message}")
    print(f"[PASS] {case_id}: {message}")


def expect_raises(fn: Any, exc_type: type[BaseException], needle: str) -> bool:
    try:
        fn()
        return False
    except exc_type as exc:
        return needle in str(exc)


def _write_minimal_verify_stage(project: Path) -> None:
    """Minimal deterministic gate stub for isolated dispatch testing (no external skill dependency)."""
    (project / "_tools" / "verify_stage.py").write_text(
        '''import argparse, json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "decisions" / "task_state.json"

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--stage")
    p.add_argument("--task")
    p.add_argument("--record-author")
    p.add_argument("--summary", default="")
    p.add_argument("--ref", default="")
    args = p.parse_args()
    data = json.loads(STATE.read_text(encoding="utf-8"))
    if args.record_author:
        t = data["tasks"][args.record_author]
        t["revision"] = int(t.get("revision", 0)) + 1
        t["status"] = "authored"
        t.pop("last_verify", None)
        STATE.write_text(json.dumps(data, indent=2) + "\\n", encoding="utf-8")
        print(f"AUTHOR_RECORDED {args.record_author} revision={t['revision']}")
        return 0
    if args.stage == "all" and args.task:
        t = data["tasks"][args.task]
        t["status"] = "green"
        t["last_verify"] = {"revision": t["revision"], "exit_code": 0}
        STATE.write_text(json.dumps(data, indent=2) + "\\n", encoding="utf-8")
        print(f"GREEN {args.task} rev={t['revision']}")
        return 0
    return 2

if __name__ == "__main__":
    raise SystemExit(main())
''',
        encoding="utf-8",
    )


def _setup_mock_project(base: Path) -> tuple[Path, str, str]:
    project = base / "proj"
    for d in ("_tools", "decisions", "contracts", "review_loop", "templates", "allowed", "_orch/04_audit"):
        (project / d).mkdir(parents=True, exist_ok=True)
    for script in ("prompt_transport.py", "audit_dispatch.py", "run_loop.py", "probe_adapters.py"):
        shutil.copy2(SCRIPT_DIR / script, project / "_tools" / script)
    _write_minimal_verify_stage(project)

    tmpl_src = SKILL_OR_PROJECT_ROOT / "templates" / "independent_audit_prompt.md"
    if not tmpl_src.is_file():
        tmpl_src = SKILL_OR_PROJECT_ROOT / "templates" / "independent_design_audit_prompt.md"
    shutil.copy2(tmpl_src, project / "templates" / "independent_audit_prompt.md")

    (project / "allowed" / "artifact.txt").write_text("PRIVATE_BODY_V1\n", encoding="utf-8")
    (project / "decisions" / "task_state.json").write_text(
        json.dumps({"tasks": {"T-1": {"status": "pending", "revision": 0, "attempts": 0}}}, indent=2) + "\n",
        encoding="utf-8",
    )
    (project / "_tools" / "mock_probe.py").write_text(
        "import sys\n_ = sys.stdin.read()\nprint('PROBE_OK')\n",
        encoding="utf-8",
    )
    (project / "_tools" / "mock_worker.py").write_text(
        "from pathlib import Path\np = Path('allowed/artifact.txt')\np.write_text(p.read_text() + 'FIXED_V2\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )

    # Pool & sealed selection
    pool = {
        "schema": "model-adapter-pool/v2",
        "candidates": [
            {
                "adapter_id": "mock_worker",
                "client": "mock",
                "model": "worker-m1",
                "host": "local_cli",
                "transport": "direct_cli",
                "command": ["python", "-I", "_tools/mock_probe.py"],
                "prompt_transport": "stdin",
            },
            {
                "adapter_id": "mock_codex",
                "client": "codex",
                "model": "test-sol",
                "host": "local_cli",
                "transport": "direct_cli",
                "command": ["python", "-I", "_tools/mock_probe.py"],
                "prompt_transport": "stdin",
            },
            {
                "adapter_id": "mock_codebuddy",
                "client": "codebuddy",
                "model": "test-cb",
                "host": "local_cli",
                "transport": "direct_cli",
                "command": ["python", "-I", "_tools/mock_probe.py"],
                "prompt_transport": "stdin",
            },
        ],
    }
    (project / "contracts" / "model_adapter_pool.json").write_text(json.dumps(pool, indent=2), encoding="utf-8")

    selection = {
        "schema": "project-model-selection/v2",
        "project": "DryRunProj",
        "enabled_adapter_ids": ["mock_worker", "mock_codex", "mock_codebuddy"],
        "role_assignments": {
            "worker": {
                "adapter_id": "mock_worker",
                "transport": "direct_cli",
                "model": "",
                "prompt_transport": "stdin",
                "read_only": False,
            },
            "checker": {
                "adapter_id": "mock_codex",
                "transport": "direct_cli",
                "model": "test-sol",
                "prompt_transport": "stdin",
                "read_only": True,
            },
        },
        "config_sha256": "",
    }
    sel_path = project / "contracts" / "model_selection_config.json"
    sel_path.write_text(json.dumps(selection, indent=2), encoding="utf-8")

    seal = run_cmd([sys.executable, "-I", "_tools/probe_adapters.py", "--seal-selection", "contracts/model_selection_config.json"], project)
    check(seal.returncode == 0 and "config_sha256=" in seal.stdout, "PROBE-SEAL", "canonical selection config sealed")
    sel_sha = json.loads(sel_path.read_text(encoding="utf-8"))["config_sha256"]

    probe = run_cmd(
        [sys.executable, "-I", "_tools/probe_adapters.py", "--root", ".", "--selection", "contracts/model_selection_config.json", "--out", "_orch/04_audit/probe_report.json"],
        project,
    )
    check(probe.returncode == 0 and "PROBE_OVERALL: PASS" in probe.stdout, "PROBE-EXEC", "isolated no-business-input probe passed")
    probe_sha = hashlib.sha256((project / "_orch/04_audit/probe_report.json").read_bytes()).hexdigest()

    (project / "decisions" / "active_spec.json").write_text(
        json.dumps(
            {
                "human_config_approval": {
                    "model_selection_config_sha256": sel_sha,
                    "business_traffic_allowed": True,
                },
                "adapter_probe": {
                    "overall_status": "PASS",
                    "accepted": True,
                    "report_path": "_orch/04_audit/probe_report.json",
                    "report_sha256": probe_sha,
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return project, sel_sha, probe_sha


def main() -> int:
    pt = _load_mod("dry_pt", SCRIPT_DIR / "prompt_transport.py")
    ad = _load_mod("dry_ad", SCRIPT_DIR / "audit_dispatch.py")
    passed = 0

    with tempfile.TemporaryDirectory(prefix="mao_dry_run_") as tmp:
        root = Path(tmp)

        # 1. Test init_orchestration.py (when running inside the skill directory)
        init_script = SCRIPT_DIR / "init_orchestration.py"
        if init_script.is_file() and (SKILL_OR_PROJECT_ROOT / "templates" / "review_loop_config.example.json").is_file():
            scaff = root / "scaffolded"
            res = run_cmd(
                [sys.executable, "-I", str(init_script), "--root", str(scaff), "--project", "CleanDemo", "--mode", "codex-cli", "--with-design-orch"],
                root,
            )
            cfg_text = (scaff / "review_loop" / "config.example.json").read_text(encoding="utf-8")
            cfg_obj = json.loads(cfg_text)
            gi_text = (scaff / ".gitignore").read_text(encoding="utf-8")
            check(
                res.returncode == 0
                and (scaff / "contracts" / "downstream_workflow_manifest.json").is_file()
                and (scaff / "_tools" / "probe_adapters.py").is_file()
                and (scaff / "_orch" / "00_brief.md").is_file()
                and cfg_obj["worker"]["prompt_transport"] == "stdin"
                and "review_loop/runs/" in gi_text
                and all(leak not in cfg_text for leak in ("weytoken", "cqtc-analysis", "DESIGN-006")),
                "INIT-SCAFFOLD",
                "init_orchestration creates clean, de-hardcoded skeleton + .gitignore",
            )
            passed += 1

        # 2. Windows .cmd shim unwrapping
        shim_dir = root / "shim_test"
        (shim_dir / "node_modules" / "pkg").mkdir(parents=True)
        cli_js = shim_dir / "node_modules" / "pkg" / "cli.js"
        cli_js.write_text("console.log('ok');\n", encoding="utf-8")
        shim_cmd = shim_dir / "tool.cmd"
        shim_cmd.write_text('@ECHO off\r\n"%~dp0\\node_modules\\pkg\\cli.js" %*\r\n', encoding="utf-8")
        unwrapped = pt.unwrap_windows_shim(shim_cmd)
        if shutil.which("node"):
            check(bool(unwrapped) and len(unwrapped) == 2 and Path(unwrapped[1]).resolve() == cli_js.resolve(), "WIN-SHIM-UNWRAP", "unwrapped .cmd shim to [node, cli.js]")
        else:
            check(unwrapped is None, "WIN-SHIM-UNWRAP", "no node on PATH; safe fallback")
        passed += 1

        # 3. Zero-proxy enforcement (cmd + flags + env)
        for bad_cmd, bad_env in (
            (["codex", "exec", "agycli"], {}),
            (["codex", "--proxy", "http://127.0.0.1:8080"], {}),
            (["codex", "exec"], {"HTTPS_PROXY": "http://127.0.0.1:7890"}),
            (["codex", "exec"], {"MY_ROUTE": "codex->agycli"}),
        ):
            check(expect_raises(lambda c=bad_cmd, e=bad_env: pt.reject_proxy_chain(c, e), SystemExit, "HALT"), "PROXY-BLOCK", f"blocked {bad_cmd} env={bad_env}")
        pt.reject_proxy_chain(["codex", "exec", "--ephemeral"], {"SAFE_VAR": "1"})
        passed += 1

        # 4. R-018 thin prompt anti-spoiling & isolation
        blind_root = root / "blind_ws"
        (blind_root / "docs").mkdir(parents=True)
        (blind_root / "docs" / "brief.md").write_text("# brief\n", encoding="utf-8")
        thin_ok = pt.build_thin_prompt(
            agent_id="opt_a",
            output_path="_orch/01_blind_specs/opt_a_raw.md",
            objective="设计阶段划分与状态流转",
            dimensions=["角色边界", "失败恢复"],
            out_of_scope="不写业务代码",
            path_pointers=["docs/brief.md"],
            blind_dir="_orch/01_blind_specs",
            root=blind_root,
        )
        check(thin_ok.within_budget and thin_ok.base_prompt_bytes <= 1024, "R018-THIN-OK", f"valid thin prompt ({thin_ok.base_prompt_bytes}B)")
        check(
            expect_raises(
                lambda: pt.build_thin_prompt(
                    agent_id="opt_b",
                    output_path="_orch/01_blind_specs/opt_b_raw.md",
                    objective="主控建议采用 FastAPI 服务",
                    dimensions=["架构"],
                    out_of_scope="无",
                    path_pointers=["docs/brief.md"],
                    blind_dir="_orch/01_blind_specs",
                    root=blind_root,
                ),
                ValueError,
                "anti-spoiling",
            ),
            "R018-ANTI-SPOIL",
            "prior-answer spoiling blocked",
        )
        check(
            expect_raises(
                lambda: pt.build_thin_prompt(
                    agent_id="opt_c",
                    output_path="_orch/01_blind_specs/opt_c_raw.md",
                    objective="独立设计",
                    dimensions=["架构"],
                    out_of_scope="无",
                    path_pointers=["_orch/01_blind_specs/opt_a_raw.md"],
                    blind_dir="_orch/01_blind_specs",
                    root=blind_root,
                ),
                ValueError,
                "cannot read inside blind_dir",
            ),
            "R018-BLIND-ISO",
            "cross-blind read blocked",
        )
        passed += 1

        # 5. Semantic Codex & CodeBuddy CLI validation (no brittle argv lock)
        for good_cmd in (
            ["codex", "exec", "--json", "--sandbox", "read-only", "--ephemeral", "--no-subagents", "-m", "any-model", "-c", 'model_reasoning_effort="medium"', "-"],
            ["codebuddy", "-p", "--model", "any-cb", "--output-format", "json", "--no-session-persistence", "--tools", ""],
        ):
            ad._validate_checker_cli_semantics(good_cmd, {"adapter_id": "test"})
        for bad_cmd in (
            ["codex", "exec", "--sandbox", "read-only", "--no-subagents", "--json", "-m", "m1", "-"],  # missing --ephemeral
            ["codex", "exec", "resume", "abc", "--ephemeral", "--sandbox", "read-only", "--no-subagents", "--json", "-m", "m1", "-"],
            ["codex", "exec", "--full-auto", "--ephemeral", "--sandbox", "read-only", "--no-subagents", "--json", "-m", "m1", "-"],
            ["codebuddy", "-p", "--output-format", "json", "--tools", ""],  # missing --no-session-persistence
        ):
            check(expect_raises(lambda c=bad_cmd: ad._validate_checker_cli_semantics(c, {"adapter_id": "test"}), ValueError, ""), "AUDIT-SEMANTIC-REJECT", f"rejected unsafe CLI: {bad_cmd[:4]}")
        check(True, "AUDIT-SEMANTIC-OK", "flexible semantic validation accepts Codex (any effort/order) & CodeBuddy")
        passed += 1

        # 6. Full end-to-end project setup with sealed selection + accepted probe
        project, _, _ = _setup_mock_project(root)
        passed += 2  # PROBE-SEAL + PROBE-EXEC

        # 7. Mock Codex JSONL checker (batch reader using audit_index.json -> verifies P1-1 fix!)
        (project / "_tools" / "mock_codex_checker.py").write_text(
            '''import hashlib, json, os, sys, uuid
from pathlib import Path
prompt = sys.stdin.buffer.read().decode("utf-8")
if os.environ.get("TEST_INVALID") == "1":
    print("APPROVED: raw text not jsonl")
    sys.exit(0)
idx_path = prompt.split("清单 ")[-1].split("，")[0]
idx_sha = prompt.split("SHA-256 ")[-1].strip()
assert hashlib.sha256(Path(idx_path).read_bytes()).hexdigest() == idx_sha
index = json.loads(Path(idx_path).read_text(encoding="utf-8"))
body = Path("allowed/artifact.txt").read_text(encoding="utf-8")
if "FIXED_V2" in body:
    assert "previous_review" in index and "diff" in index
    verdict = "APPROVED: fixed verified\\n- CHK-1 | PASS | allowed/artifact.txt#2 | FIXED_V2 present | verify fix | —"
else:
    verdict = "CHANGES_REQUESTED (P1): missing fix\\n- CHK-1 | FAIL | allowed/artifact.txt#1 | missing FIXED_V2 | verify fix | add FIXED_V2"

# Notice: command only mentions audit_index.json (batch loop), NOT allowed/artifact.txt!
batch_cmd = f"python -I -c \\"import json; d=json.load(open('{idx_path}')); print(list(d['files']))\\""
for ev in (
    {"type": "thread.started", "thread_id": str(uuid.uuid4())},
    {"type": "item.completed", "item": {"type": "error", "severity": "warning", "message": "synthetic sandbox warn"}},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"type": "command_execution", "command": batch_cmd, "aggregated_output": "['allowed/artifact.txt']\\n", "exit_code": 0, "status": "completed"}},
    {"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": verdict}},
    {"type": "turn.completed", "usage": {"input_tokens": 120, "cached_input_tokens": 20}},
):
    print(json.dumps(ev))
''',
            encoding="utf-8",
        )

        # Round 1: skip-worker -> CHANGES_REQUESTED (exit 1), using batch-read command
        run_cmd([sys.executable, "-I", "_tools/verify_stage.py", "--record-author", "T-1", "--summary", "v1", "--ref", "allowed/artifact.txt"], project)
        cfg = {
            "schema": "maker-checker-loop/v2",
            "max_rounds": 1,
            "governance_mode": "enforced",
            "model_selection_file": "contracts/model_selection_config.json",
            "verify_cmd": ["python", "-I", "_tools/verify_stage.py", "--stage", "all", "--task", "T-1"],
            "worker": {
                "adapter_id": "mock_worker",
                "command": ["python", "-I", "_tools/mock_worker.py"],
                "prompt": "fix allowed/artifact.txt",
                "prompt_transport": "stdin",
            },
            "checker": {
                "adapter_id": "mock_codex",
                "command": ["python", "-I", "_tools/mock_codex_checker.py", "--ephemeral", "--sandbox", "read-only", "-m", "test-sol"],
                "prompt_transport": "stdin",
                "dispatch_mode": "independent_audit",
                "session_resume": False,
                "output_mode": "auto_json_to_blockers",
                "usage_accounting": "per_turn",
                "audit": {"files": ["allowed/artifact.txt"], "checks": {"CHK-1": "verify fix"}},
            },
        }
        cfg_path = project / "review_loop" / "config.local.json"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        r1 = run_cmd([sys.executable, "-I", "_tools/run_loop.py", "--config", "review_loop/config.local.json", "--run-id", "codex-r1", "--skip-worker"], project)
        st1 = json.loads((project / "review_loop/state.json").read_text(encoding="utf-8"))
        check(
            r1.returncode == 1
            and st1["status"] == "changes_requested"
            and st1["rounds"][0]["cache_telemetry"]["read_evidence_calls"] == 1
            and st1["governance"]["governance_mode"] == "enforced",
            "AUDIT-BATCH-READ-AND-GOV",
            "enforced governance + batch audit_index.json read accepted (exit 1 CHANGES_REQUESTED)",
        )
        passed += 1

        # Round 2: worker runs, re-audit with previous_review + diff -> APPROVED (exit 0)
        old_rev = "review_loop/runs/codex-r1/round-01/review_blockers.md"
        (project / "allowed" / "v2.diff").write_text("+FIXED_V2\n", encoding="utf-8")
        run_cmd([sys.executable, "-I", "_tools/verify_stage.py", "--record-author", "T-1", "--summary", "v2", "--ref", "allowed/artifact.txt"], project)
        cfg["checker"]["audit"].update(previous_review=old_rev, diff="allowed/v2.diff")
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        r2 = run_cmd([sys.executable, "-I", "_tools/run_loop.py", "--config", "review_loop/config.local.json", "--run-id", "codex-r2"], project)
        st2 = json.loads((project / "review_loop/state.json").read_text(encoding="utf-8"))
        check(
            r2.returncode == 0
            and st2["status"] == "passed"
            and st2["rounds"][0]["thread_id"] != st1["rounds"][0]["thread_id"],
            "AUDIT-REAUDIT-PASS",
            "fresh re-audit with worker + previous_review + diff passed",
        )
        passed += 1

        # 8. Test CodeBuddy JSON Checker end-to-end (role swap!)
        (project / "_tools" / "mock_cb_checker.py").write_text(
            '''import json, sys, uuid
prompt = sys.stdin.buffer.read().decode("utf-8")
idx_path = prompt.split("清单 ")[-1].split("，")[0]
payload = [
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "read_file", "input": {"path": idx_path}}]}},
    {
        "type": "result",
        "is_error": False,
        "session_id": str(uuid.uuid4()),
        "result": "APPROVED: codebuddy verified\\n- CHK-1 | PASS | allowed/artifact.txt#2 | FIXED_V2 verified | verify fix | —",
        "usage": {"input_tokens": 200, "cache_read_input_tokens": 50},
    },
]
print(json.dumps(payload))
''',
            encoding="utf-8",
        )
        sel_path = project / "contracts" / "model_selection_config.json"
        sel_obj = json.loads(sel_path.read_text(encoding="utf-8"))
        sel_obj["role_assignments"]["checker"] = {
            "adapter_id": "mock_codebuddy",
            "transport": "direct_cli",
            "model": "test-cb",
            "prompt_transport": "stdin",
            "read_only": True,
        }
        sel_path.write_text(json.dumps(sel_obj, indent=2), encoding="utf-8")
        run_cmd([sys.executable, "-I", "_tools/probe_adapters.py", "--seal-selection", "contracts/model_selection_config.json"], project)
        new_sha = json.loads(sel_path.read_text(encoding="utf-8"))["config_sha256"]
        spec_path = project / "decisions" / "active_spec.json"
        spec_obj = json.loads(spec_path.read_text(encoding="utf-8"))
        spec_obj["human_config_approval"]["model_selection_config_sha256"] = new_sha
        spec_path.write_text(json.dumps(spec_obj, indent=2), encoding="utf-8")

        cfg["checker"]["adapter_id"] = "mock_codebuddy"
        cfg["checker"]["command"] = ["python", "-I", "_tools/mock_cb_checker.py", "--no-session-persistence", "--sandbox", "read-only", "-m", "test-cb"]
        cfg["checker"]["output_mode"] = "codebuddy_json_to_blockers"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        r_cb = run_cmd([sys.executable, "-I", "_tools/run_loop.py", "--config", "review_loop/config.local.json", "--run-id", "cb-r1", "--skip-worker"], project)
        st_cb = json.loads((project / "review_loop/state.json").read_text(encoding="utf-8"))
        check(
            r_cb.returncode == 0
            and st_cb["status"] == "passed"
            and st_cb["rounds"][0]["cache_telemetry"]["format"] == "codebuddy_json"
            and st_cb["rounds"][0]["cache_telemetry"]["uncached_input_tokens"] == 150,
            "AUDIT-CODEBUDDY-E2E",
            "CodeBuddy JSON checker passed end-to-end under enforced governance",
        )
        passed += 1

        # 9. Security guards: reference_files as PASS, echo spoof, blocked MCP (Codex & CodeBuddy), drift
        idx = json.loads((project / "review_loop/runs/codex-r2/round-01/audit_index.json").read_text(encoding="utf-8"))
        check(
            expect_raises(lambda: ad.validate("APPROVED: bad\n- CHK-1 | PASS | allowed/v2.diff#1 | diff | r | —", idx), ValueError, "PASS evidence"),
            "GUARD-REF-AS-PASS",
            "reference .diff rejected as PASS evidence",
        )
        echo_spoof = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "t-e"}),
            json.dumps({"type": "turn.started"}),
            json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "echo allowed/artifact.txt", "aggregated_output": "allowed/artifact.txt\n", "exit_code": 0, "status": "completed"}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": "APPROVED: ok\n- CHK-1 | PASS | allowed/artifact.txt#1 | ok | r | —"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 50, "cached_input_tokens": 0}}),
        ])
        check(
            expect_raises(lambda: ad.finish(project, project / "review_loop/runs/codex-r2/round-01", st2["rounds"][0], echo_spoof, latency_ms=1), ValueError, "No successful read-only"),
            "GUARD-ECHO-SPOOF",
            "echo spoof blocked",
        )
        cb_mcp = json.dumps([
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "mcp__cua_repl__js", "input": {"code": "await cua.getState()"}}]}},
            {"type": "result", "is_error": False, "session_id": "s1", "result": "APPROVED: ok\n- CHK-1 | PASS | allowed/artifact.txt#1 | ok | r | —", "usage": {"input_tokens": 10, "cache_read_input_tokens": 0}},
        ])
        check(
            expect_raises(lambda: ad.inspect_turn(cb_mcp, allowed_paths=set(idx["files"]), output_mode="codebuddy_json_to_blockers"), ValueError, "Prohibited MCP"),
            "GUARD-CB-MCP-BLOCK",
            "prohibited desktop MCP blocked in CodeBuddy JSON",
        )
        (project / "allowed/artifact.txt").write_text("MUTATED_MID_AUDIT\n", encoding="utf-8")
        check(
            expect_raises(
                lambda: ad.finish(project, project / "review_loop/runs/codex-r2/round-01", st2["rounds"][0], (project / "review_loop/runs/codex-r2/round-01/checker.stdout.log").read_text(encoding="utf-8"), latency_ms=1),
                ValueError,
                "Evidence changed",
            ),
            "GUARD-DRIFT",
            "mid-audit file mutation rejected",
        )
        passed += 1

        # 10. v1.1 enhancements: zero-telemetry env, net-delta patch on dirty tree, repo write lock, live_status, controlled worker resume
        safe_env = pt.build_safe_subprocess_env({"CUSTOM_KEY": "ok", "PLACEHOLDER": "<skip>"})
        check(
            safe_env.get("CODEX_TELEMETRY") == "0"
            and safe_env.get("DO_NOT_TRACK") == "1"
            and safe_env.get("CUSTOM_KEY") == "ok"
            and "PLACEHOLDER" not in safe_env,
            "V11-NO-TELEMETRY",
            "default CODEX_TELEMETRY=0 and DO_NOT_TRACK=1 injected without touching user config",
        )

        # Verify r2 captured net_delta.patch & live_status.json cleanly
        r2_patch = project / "review_loop/runs/codex-r2/round-01/net_delta.patch"
        r2_sum = json.loads((project / "review_loop/runs/codex-r2/round-01/net_delta_summary.json").read_text(encoding="utf-8"))
        live_st = json.loads((project / "review_loop/live_status.json").read_text(encoding="utf-8"))
        check(
            r2_patch.is_file()
            and "+FIXED_V2" in r2_patch.read_text(encoding="utf-8")
            and r2_sum["modified"] == ["allowed/artifact.txt"]
            and r2_sum["lines_added"] >= 1
            and live_st["schema"] == "orchestrator-live-status/v1"
            and live_st["phase"] == "finished",
            "V11-NET-DELTA-AND-LIVE",
            "net_delta.patch excluded dirty unrelated files and live_status.json updated",
        )

        # Dirty pre-existing file must NOT appear in net_delta.patch
        dirty_ws = root / "dirty_delta"
        dirty_ws.mkdir()
        (dirty_ws / "pre_dirty.txt").write_text("OLD_DIRTY_UNCOMMITTED\n", encoding="utf-8")
        (dirty_ws / "target.txt").write_text("line1\n", encoding="utf-8")
        base_snap = pt.capture_workspace_baseline(dirty_ws)
        (dirty_ws / "target.txt").write_text("line1\nline2\n", encoding="utf-8")
        (dirty_ws / "new_file.txt").write_text("hello\n", encoding="utf-8")
        delta_sum = pt.compute_net_delta_patch(
            dirty_ws,
            base_snap,
            out_patch=dirty_ws / "out.patch",
            out_summary=dirty_ws / "out.json",
        )
        delta_txt = (dirty_ws / "out.patch").read_text(encoding="utf-8")
        check(
            delta_sum["added"] == ["new_file.txt"]
            and delta_sum["modified"] == ["target.txt"]
            and "pre_dirty.txt" not in delta_txt
            and "+line2" in delta_txt,
            "V11-DIRTY-TREE-ISOLATION",
            "pre-existing dirty files cleanly excluded from net_delta.patch",
        )

        # Repo-level cross-process serial write lock contention must HALT (exit 2) without clobbering state.json
        (project / ".git").mkdir(exist_ok=True)
        prev_state_bytes = (project / "review_loop/state.json").read_bytes()
        with pt.RepoWriteLock(project, owner="holder-test"):
            r_lock = run_cmd(
                [sys.executable, "-I", "_tools/run_loop.py", "--config", "review_loop/config.local.json", "--run-id", "lock-blocked", "--skip-worker"],
                project,
            )
            check(
                r_lock.returncode == 2
                and "WRITE_LOCK_CONTENTION" in r_lock.stdout
                and (project / "review_loop/state.json").read_bytes() == prev_state_bytes,
                "V11-REPO-WRITE-LOCK",
                "concurrent run_loop blocked with exit 2 without clobbering active state.json",
            )

        # Controlled worker --worker-resume: blocked without allow_resume, works when explicitly authorized
        r_no_res = run_cmd(
            [sys.executable, "-I", "_tools/run_loop.py", "--config", "review_loop/config.local.json", "--run-id", "res-denied", "--worker-resume"],
            project,
        )
        st_no_res = json.loads((project / "review_loop/state.json").read_text(encoding="utf-8"))
        check(
            r_no_res.returncode == 2 and "allow_resume=true" in st_no_res.get("halt_detail", ""),
            "V11-WORKER-RESUME-GUARD",
            "--worker-resume rejected unless worker.allow_resume=true",
        )

        # Restore artifact and run an authorized --worker-resume using .patch as re-audit diff
        (project / "allowed/artifact.txt").write_text("PRIVATE_BODY_V1\n", encoding="utf-8")
        (project / "_tools/mock_worker_resume.py").write_text(
            "import os\nfrom pathlib import Path\nassert os.environ.get('CODEX_TELEMETRY') == '0'\n"
            "Path('allowed/artifact.txt').write_text('PRIVATE_BODY_V1\\nFIXED_V2\\nRESUMED_V3\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        run_cmd([sys.executable, "-I", "_tools/verify_stage.py", "--record-author", "T-1", "--summary", "v3", "--ref", "allowed/artifact.txt"], project)
        cfg["worker"]["allow_resume"] = True
        cfg["worker"]["resume_command"] = ["python", "-I", "_tools/mock_worker_resume.py"]
        cfg["checker"]["audit"]["diff"] = "review_loop/runs/codex-r2/round-01/net_delta.patch"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        r_res_ok = run_cmd(
            [sys.executable, "-I", "_tools/run_loop.py", "--config", "review_loop/config.local.json", "--run-id", "res-ok", "--worker-resume"],
            project,
        )
        st_res_ok = json.loads((project / "review_loop/state.json").read_text(encoding="utf-8"))
        check(
            r_res_ok.returncode == 0
            and st_res_ok["status"] == "passed"
            and st_res_ok["rounds"][0]["is_resume"] is True
            and "RESUMED_V3" in (project / "review_loop/runs/res-ok/round-01/net_delta.patch").read_text(encoding="utf-8"),
            "V11-WORKER-RESUME-AND-PATCH-REF",
            "authorized --worker-resume passed with CODEX_TELEMETRY=0 and .patch reference diff",
        )
        passed += 1

    print(f"DRY_RUN: {passed} test groups passed (100% isolated tempdir)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
