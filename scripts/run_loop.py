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

sys.dont_write_bytecode = True


def _load_sibling(name: str) -> Any:
    module_path = Path(__file__).resolve().with_name(name + ".py")
    spec = importlib.util.spec_from_file_location(name, module_path)
    if not spec or not spec.loader:
        raise SystemExit(f"HALT: cannot load sibling module {module_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


PT = _load_sibling("prompt_transport")
audit = _load_sibling("audit_dispatch")

ROOT = Path(__file__).resolve().parents[1]
LOOP_ROOT = ROOT / "review_loop"
BLOCKERS = LOOP_ROOT / "review_blockers.md"


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def command_env(values: dict[str, str]) -> dict[str, str]:
    return PT.build_safe_subprocess_env(values)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def write_live_status(
    run_root: Path | None,
    *,
    run_id: str,
    task_id: str,
    phase: str,
    status: str,
    started_at: str,
    started_ns: int,
    extra: dict[str, Any] | None = None,
) -> None:
    payload: dict[str, Any] = {
        "schema": "orchestrator-live-status/v1",
        "run_id": run_id,
        "task_id": task_id,
        "phase": phase,
        "status": status,
        "pid": os.getpid(),
        "started_at": started_at,
        "updated_at": now(),
        "elapsed_ms": (time.perf_counter_ns() - started_ns) // 1_000_000,
    }
    if extra:
        payload.update(extra)
    if run_root is not None:
        try:
            _atomic_write_json(run_root / "live_status.json", payload)
        except OSError:
            pass
    try:
        _atomic_write_json(audit.checked_path(ROOT, "review_loop/live_status.json"), payload)
    except (OSError, ValueError):
        pass


def _resolve_worker_command(worker: dict[str, Any], *, worker_resume: bool) -> tuple[list[str], bool]:
    if not worker_resume:
        return [str(x) for x in worker["command"]], False
    if str(worker.get("dispatch_mode", "standard")) == "blind_dispatch":
        raise ValueError("HALT: --worker-resume is forbidden under R-018 blind_dispatch")
    if worker.get("allow_resume") is not True:
        raise ValueError("HALT: --worker-resume requires explicit worker.allow_resume=true in config")
    resume_cmd = worker.get("resume_command")
    if not isinstance(resume_cmd, list) or not resume_cmd:
        raise ValueError("HALT: --worker-resume requires non-empty worker.resume_command in config")
    return [str(x) for x in resume_cmd], True


def skill_reminder(role_config: dict[str, Any]) -> str:
    selections: list[str] = []
    for group in ("required_skills", "project_skills"):
        for item in role_config.get(group, []):
            name = str(item.get("name", "<unnamed-skill>"))
            path = str(item.get("path", ""))
            selections.append(f"- {name}: {path or '<human must choose a path>'}")
    if not selections:
        return "Manual skill selection is required before this run. Read review_loop/skill_selection.example.json and choose skills for this CLI."
    return "Before work, confirm the human-selected skills and read their files:\n" + "\n".join(selections)


def resolve_executable(command: list[str]) -> list[str]:
    return PT.resolve_executable_command(command, python_exe=sys.executable)


def reject_proxy_chain(command: list[str], env: dict[str, str] | None = None) -> None:
    PT.reject_proxy_chain(command, env)


def sanitize_prompt_for_command(command: list[str], prompt: str) -> str:
    if command and command[0].lower().endswith((".cmd", ".bat")):
        return " ".join(prompt.splitlines())
    return prompt


def _decode_stream(data: str | bytes | None) -> str:
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return str(data or "")


def write_preview(path: Path, text: str, limit: int = 2048) -> None:
    if len(text) <= limit:
        preview = text
    else:
        marker = "\n...[PREVIEW_TRUNCATED; full log: " + path.name + "]...\n"
        available = max(0, limit - len(marker))
        head = available // 2
        tail = available - head
        preview = text[:head] + marker + text[-tail:]
    path.with_name(path.stem + ".preview.md").write_text(preview, encoding="utf-8")


def run_process(
    command: list[str],
    prompt: str,
    env: dict[str, str],
    output_dir: Path,
    name: str,
    prompt_transport: str = "arg",
    *,
    max_arg_bytes: int = PT.DEFAULT_MAX_ARG_PROMPT_BYTES,
    prompt_meta: dict[str, Any] | None = None,
    timeout: int = 300,
) -> tuple[int, str]:
    reject_proxy_chain(command, env)
    resolved_exec = resolve_executable(command)
    reject_proxy_chain(resolved_exec, env)

    safe_prompt = sanitize_prompt_for_command(resolved_exec, prompt)
    try:
        effective_transport, resolved_cmd = PT.resolve_prompt_transport(
            resolved_exec, safe_prompt, prompt_transport, max_arg_bytes=max_arg_bytes
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    reject_proxy_chain(resolved_cmd, env)

    manifest_cmd = (
        [tok if tok != safe_prompt else "<inline_prompt_redacted>" for tok in resolved_cmd]
        if effective_transport == "arg" and len(safe_prompt) > 256
        else resolved_cmd
    )
    manifest: dict[str, Any] = {
        **(prompt_meta or {}),
        "name": name,
        "requested_transport": prompt_transport,
        "transport": effective_transport,
        "max_arg_prompt_bytes": max_arg_bytes,
        "prompt_bytes": len(prompt.encode("utf-8")),
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "command": manifest_cmd,
    }
    (output_dir / f"{name}.prompt_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        f"[run_loop] starting {name} -> {resolved_cmd[0]} transport={effective_transport} "
        f"prompt_bytes={manifest['prompt_bytes']}",
        flush=True,
    )
    try:
        process_kwargs: dict[str, Any] = {
            "cwd": ROOT,
            "env": env,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "capture_output": True,
            "check": False,
            "timeout": timeout,
        }
        if effective_transport == "stdin":
            process_kwargs["input"] = safe_prompt
        else:
            process_kwargs["stdin"] = subprocess.DEVNULL
        completed = subprocess.run(resolved_cmd, **process_kwargs)
    except subprocess.TimeoutExpired as exc:
        stdout_text = _decode_stream(exc.stdout)
        stderr_text = f"TIMEOUT after {exc.timeout}s\n{_decode_stream(exc.stderr)}"
        for suffix, body in (("stdout.log", stdout_text), ("stderr.log", stderr_text)):
            p = output_dir / f"{name}.{suffix}"
            p.write_text(body, encoding="utf-8")
            write_preview(p, body)
        print(f"[run_loop] {name} TIMEOUT after {exc.timeout}s", flush=True)
        return 124, ""
    except OSError as exc:
        err = f"Failed to start {resolved_cmd[0]}: {exc}\n"
        for suffix, body in (("stdout.log", ""), ("stderr.log", err)):
            p = output_dir / f"{name}.{suffix}"
            p.write_text(body, encoding="utf-8")
            write_preview(p, body)
        print(f"[run_loop] {name} failed to start: {exc}", flush=True)
        return 127, ""

    for suffix, body in (("stdout.log", completed.stdout), ("stderr.log", completed.stderr)):
        p = output_dir / f"{name}.{suffix}"
        p.write_text(body, encoding="utf-8")
        write_preview(p, body)
    print(f"[run_loop] {name} finished exit={completed.returncode} stdout_bytes={len(completed.stdout)}", flush=True)
    return completed.returncode, completed.stdout


def main() -> int:
    parser = argparse.ArgumentParser(description="Single-task worker + gate + independent read-only checker dispatcher")
    parser.add_argument("--config", default="review_loop/config.example.json")
    parser.add_argument("--run-id", default=datetime.now().strftime("%Y%m%dT%H%M%S%f"))
    parser.add_argument("--skip-worker", action="store_true")
    parser.add_argument(
        "--worker-resume",
        action="store_true",
        help="Use worker.resume_command for controlled rework (requires worker.allow_resume=true; Checker never resumes)",
    )
    args = parser.parse_args()

    started_at = now()
    started_ns = time.perf_counter_ns()
    state: dict[str, Any] = {
        "schema": "maker-checker-loop-state/v2",
        "run_id": args.run_id,
        "started_at": started_at,
        "rounds": [],
    }
    run_root: Path | None = None
    task = ""
    live_extra: dict[str, Any] = {"worker_is_resume": False}

    try:
        clean_run_id = PT.validate_run_id(args.run_id)
    except ValueError as exc:
        print(f"HALTED {exc} run_id={args.run_id}")
        return 2

    try:
        lock = PT.RepoWriteLock(ROOT, owner=clean_run_id)
        lock.acquire()
    except PT.WriteLockError as exc:
        # Do not overwrite global state.json/live_status.json owned by the active holder.
        print(f"HALTED WRITE_LOCK_CONTENTION {exc} run_id={clean_run_id}")
        return 2

    try:
        for rel in ("review_loop/state.json", "review_loop/live_status.json", "review_loop/review_blockers.md"):
            audit.checked_path(ROOT, rel)
        run_dir = audit.checked_path(ROOT, f"review_loop/runs/{clean_run_id}")
        run_dir.mkdir(parents=True, exist_ok=False)
        run_root = run_dir
        write_live_status(
            run_root,
            run_id=clean_run_id,
            task_id="",
            phase="initializing",
            status="running",
            started_at=started_at,
            started_ns=started_ns,
            extra=live_extra,
        )
        if BLOCKERS.exists():
            BLOCKERS.replace(run_root / "previous_review_blockers.md")
        round_dir = audit.checked_path(ROOT, f"review_loop/runs/{clean_run_id}/round-01")
        round_dir.mkdir()

        config = load_json(audit.checked_path(ROOT, args.config))
        task = audit.check_dispatch(config)
        state["task_id"] = task
        checker = config["checker"]
        reject_proxy_chain(checker["command"], checker.get("env") or {})
        state["governance"] = PT.validate_runtime_governance(
            config, root=ROOT, skip_worker=args.skip_worker, resolve_exec_fn=resolve_executable
        )

        gate_state = load_json(audit.checked_path(ROOT, "decisions/task_state.json"))["tasks"][task]
        if gate_state.get("halted_reason") or gate_state.get("halt_reason"):
            raise ValueError("Task is halted")
        if gate_state.get("status") in ("accepted", "done") or (
            gate_state.get("accepted_revision") and gate_state["accepted_revision"] == gate_state["revision"]
        ):
            raise ValueError("Task is already accepted")

        result: dict[str, Any] = {
            "round": 1,
            "worker_exit": 0,
            "verify_exit": None,
            "checker_exit": None,
            "is_resume": False,
            "verdict": "",
        }
        state["rounds"].append(result)

        if args.skip_worker:
            if args.worker_resume:
                raise ValueError("HALT: --worker-resume cannot be combined with --skip-worker")
            (round_dir / "worker.prompt.txt").write_text("[SKIPPED]\n", encoding="utf-8")
        else:
            worker = config["worker"]
            worker_cmd, is_resume = _resolve_worker_command(worker, worker_resume=args.worker_resume)
            result["is_resume"] = is_resume
            live_extra["worker_is_resume"] = is_resume
            worker_prompt, worker_meta = PT.build_worker_prompt(
                worker, skill_reminder_text=skill_reminder(worker), root=ROOT
            )
            worker_meta["worker_is_resume"] = is_resume
            (round_dir / "worker.prompt.txt").write_text(worker_prompt, encoding="utf-8")

            baseline = PT.capture_workspace_baseline(ROOT)
            write_live_status(
                run_root,
                run_id=clean_run_id,
                task_id=task,
                phase="worker",
                status="running",
                started_at=started_at,
                started_ns=started_ns,
                extra=live_extra,
            )
            result["worker_exit"], _ = run_process(
                worker_cmd,
                worker_prompt,
                command_env(worker.get("env", {})),
                round_dir,
                "worker",
                worker.get("prompt_transport", "arg"),
                prompt_meta=worker_meta,
                timeout=int(worker.get("timeout", 600)),
            )
            net_delta = PT.compute_net_delta_patch(
                ROOT,
                baseline,
                out_patch=round_dir / "net_delta.patch",
                out_summary=round_dir / "net_delta_summary.json",
            )
            result["net_delta"] = net_delta
            live_extra["net_delta"] = {
                "patch_path": net_delta["patch_path"],
                "changed_count": net_delta["changed_count"],
                "lines_added": net_delta["lines_added"],
                "lines_removed": net_delta["lines_removed"],
            }
            print(
                f"[run_loop] net_delta added={len(net_delta['added'])} modified={len(net_delta['modified'])} "
                f"deleted={len(net_delta['deleted'])} +{net_delta['lines_added']}/-{net_delta['lines_removed']} "
                f"patch={net_delta['patch_path']}",
                flush=True,
            )
            if result["worker_exit"]:
                raise ValueError("Worker failed")

        write_live_status(
            run_root,
            run_id=clean_run_id,
            task_id=task,
            phase="verify_gate",
            status="running",
            started_at=started_at,
            started_ns=started_ns,
            extra=live_extra,
        )
        gate_env = PT.build_safe_subprocess_env({})
        gate_env.pop("OFFLINE_ICM_INSIDE_VERIFY", None)
        gate = subprocess.run(
            resolve_executable(config["verify_cmd"]),
            cwd=ROOT,
            env=gate_env,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=120,
        )
        for stream in ("stdout", "stderr"):
            (round_dir / f"verify.{stream}.log").write_text(getattr(gate, stream), encoding="utf-8")
        result["verify_exit"] = gate.returncode
        live_extra["verify_exit"] = gate.returncode
        if gate.returncode:
            raise ValueError("Deterministic gate failed")

        prompt, meta = audit.prepare(ROOT, round_dir, task, checker)
        result.update(meta)
        (round_dir / "checker.prompt.txt").write_text(prompt, encoding="utf-8")
        write_live_status(
            run_root,
            run_id=clean_run_id,
            task_id=task,
            phase="checker",
            status="running",
            started_at=started_at,
            started_ns=started_ns,
            extra={**live_extra, "revision": meta.get("revision"), "audit_index": meta.get("audit_index")},
        )
        started = time.perf_counter_ns()
        result["checker_exit"], stdout = run_process(
            checker["command"],
            prompt,
            command_env(checker.get("env", {})),
            round_dir,
            "checker",
            "stdin",
            prompt_meta=meta,
            timeout=int(checker.get("timeout", 900)),
        )
        result["latency_ms"] = (time.perf_counter_ns() - started) // 1_000_000
        if result["checker_exit"]:
            (round_dir / "checker.cache_telemetry.json").write_text(
                json.dumps(
                    {
                        "status": "failed",
                        "latency_ms": result["latency_ms"],
                        "exit_code": result["checker_exit"],
                        "error": "Checker process failed",
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            raise ValueError("Checker process failed. See checker.stderr.log")

        try:
            verdict, telemetry = audit.finish(ROOT, round_dir, meta, stdout, latency_ms=result["latency_ms"])
        except Exception as exc:
            (round_dir / "checker.cache_telemetry.json").write_text(
                json.dumps(
                    {
                        "status": "failed",
                        "latency_ms": result["latency_ms"],
                        "exit_code": 0,
                        "error": str(exc),
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            raise

        result.update(verdict=verdict, thread_id=telemetry["thread_id"], cache_telemetry=telemetry)
        live_extra["checker_verdict"] = verdict.splitlines()[0] if verdict else ""
        live_extra["latency_ms"] = result["latency_ms"]
        state["status"] = "passed" if verdict.startswith("APPROVED:") else "changes_requested"
    except (SystemExit, ValueError, KeyError, TypeError, AttributeError, IndexError, OSError, subprocess.TimeoutExpired) as exc:
        state["status"] = "halted"
        state["halt_reason"] = "DISPATCH_FAILED"
        state["halt_detail"] = str(exc)
        live_extra["halt_reason"] = "DISPATCH_FAILED"
        live_extra["halt_detail"] = str(exc)
    finally:
        state["finished_at"] = now()
        write_live_status(
            run_root,
            run_id=clean_run_id,
            task_id=task,
            phase="finished",
            status=str(state.get("status", "halted")),
            started_at=started_at,
            started_ns=started_ns,
            extra=live_extra,
        )
        serialized = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
        if run_root:
            try:
                audit.checked_path(ROOT, f"review_loop/runs/{clean_run_id}/state.json").write_text(serialized, encoding="utf-8")
            except (OSError, ValueError):
                pass
        try:
            audit.checked_path(ROOT, "review_loop/state.json").write_text(serialized, encoding="utf-8")
        except (OSError, ValueError) as exc:
            lock.release()
            print(f"HALTED: {exc}")
            return 2
        lock.release()

    print(state["status"].upper(), state.get("halt_detail", ""), f"run_id={clean_run_id}")
    return {"passed": 0, "changes_requested": 1, "halted": 2}[state["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
