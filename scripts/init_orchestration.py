#!/usr/bin/env python3
"""
一键叠加多 Agent 编排骨架（纯 Python 标准库，支持 python -I，叠加在 offline-icm-harness 之上）

用法:
  python -I init_orchestration.py --root <项目根目录> --project "<项目名称>" \
      [--mode agy-light|agy-strong|codex-cli] [--task-id TASK-001] [--with-design-orch] [--force]
"""
from __future__ import annotations

import argparse
import shutil
import sys
from datetime import datetime
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

SKILL_DIR = Path(__file__).resolve().parent.parent
TMPL_DIR = SKILL_DIR / "templates"
SCRIPTS_DIR = SKILL_DIR / "scripts"

MODE_MAP = {
    "agy-light": "option_a_agy_light_loop",
    "agy-strong": "option_b_agy_strong_audit",
    "codex-cli": "option_c_codex_pure_cli",
}

GITIGNORE_ENTRIES = [
    "# multi-agent-orchestrator runtime artifacts",
    "review_loop/runs/",
    "review_loop/config.local.json",
    "review_loop/state.json",
    "review_loop/live_status.json",
    "review_loop/.write.lock",
    "review_loop/review_blockers.md",
]


def render_template(src: Path, dst: Path, mapping: dict[str, str], force: bool) -> str:
    if dst.exists() and not force:
        return f"SKIP (已存在): {dst}"
    dst.parent.mkdir(parents=True, exist_ok=True)
    text = src.read_text(encoding="utf-8")
    for key, val in mapping.items():
        text = text.replace(key, val)
    dst.write_text(text, encoding="utf-8", newline="\n")
    return f"CREATE: {dst}"


def copy_script(src: Path, dst: Path, force: bool) -> str:
    if dst.exists() and not force:
        return f"SKIP (已存在): {dst}"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return f"CREATE: {dst}"


def ensure_gitignore(root: Path) -> str:
    gitignore = root / ".gitignore"
    existing = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    existing_lines = {line.strip() for line in existing.splitlines()}
    missing = [entry for entry in GITIGNORE_ENTRIES if entry not in existing_lines]
    if not missing:
        return f"SKIP (已包含编排忽略项): {gitignore}"
    prefix = existing if (not existing or existing.endswith("\n")) else existing + "\n"
    suffix = ("\n" if prefix and not prefix.endswith("\n\n") else "") + "\n".join(missing) + "\n"
    gitignore.write_text(prefix + suffix, encoding="utf-8", newline="\n")
    return f"UPDATE: {gitignore} (+{len(missing)} 条编排运行时忽略规则)"


def create_design_orch(root: Path, mapping: dict[str, str], force: bool) -> list[str]:
    actions: list[str] = []
    brief = root / "_orch" / "00_brief.md"
    if not brief.exists() or force:
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text(
            f"# {mapping['{{PROJECT_NAME}}']} 工作流设计任务单\n\n"
            f"- 日期：{mapping['{{DATE}}']}\n"
            f"- 选定编排模式：`{mapping['{{ORCHESTRATION_MODE}}']}`\n"
            "- 目标：`<填写目标>`\n"
            "- 明确排除：`<填写排除边界>`\n"
            "- 完成判据：`<填写客观完成条件>`\n",
            encoding="utf-8",
            newline="\n",
        )
        actions.append(f"CREATE: {brief}")
    else:
        actions.append(f"SKIP (已存在): {brief}")

    for rel in ("_orch/01_blind_specs/.gitkeep", "_orch/02_converge/.gitkeep", "_orch/04_audit/.gitkeep"):
        p = root / rel
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("", encoding="utf-8")
            actions.append(f"CREATE: {p}")
    actions.append(render_template(TMPL_DIR / "approval.json.example", root / "_orch" / "03_approval.json.example", mapping, force))
    return actions


def main() -> int:
    parser = argparse.ArgumentParser(description="在项目中初始化 multi-agent-orchestrator 编排骨架")
    parser.add_argument("--root", required=True, help="目标项目根目录")
    parser.add_argument("--project", default="MyProject", help="项目名称")
    parser.add_argument("--mode", choices=sorted(MODE_MAP), default="agy-strong", help="编排模式（默认 agy-strong）")
    parser.add_argument("--task-id", default="TASK-001", help="示例配置中的初始任务 ID")
    parser.add_argument("--with-design-orch", action="store_true", help="同时创建 _orch/ 六段设计编排目录")
    parser.add_argument("--force", action="store_true", help="覆盖已存在的模板和脚本")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    mapping = {
        "{{PROJECT_NAME}}": args.project,
        "{{DATE}}": datetime.now().strftime("%Y-%m-%d"),
        "{{ORCHESTRATION_MODE}}": MODE_MAP[args.mode],
        "{{TASK_ID}}": args.task_id,
    }

    actions: list[str] = [
        render_template(TMPL_DIR / "downstream_workflow_contract.md", root / "contracts" / "downstream_workflow_contract.md", mapping, args.force),
        render_template(TMPL_DIR / "downstream_workflow_manifest.json", root / "contracts" / "downstream_workflow_manifest.json", mapping, args.force),
        render_template(TMPL_DIR / "model_adapter_pool.json", root / "contracts" / "model_adapter_pool.json", mapping, args.force),
        render_template(TMPL_DIR / "model_selection_config.example.json", root / "contracts" / "model_selection_config.example.json", mapping, args.force),
        render_template(TMPL_DIR / "role_matrix.md", root / "contracts" / "role_matrix.md", mapping, args.force),
        render_template(TMPL_DIR / "state_machine.json", root / "contracts" / "state_machine.json", mapping, args.force),
        render_template(TMPL_DIR / "blind_design_prompt.md", root / "templates" / "blind_design_prompt.md", mapping, args.force),
        render_template(TMPL_DIR / "independent_audit_prompt.md", root / "templates" / "independent_audit_prompt.md", mapping, args.force),
        render_template(TMPL_DIR / "review_loop_config.example.json", root / "review_loop" / "config.example.json", mapping, args.force),
        render_template(TMPL_DIR / "review_loop_README.md", root / "review_loop" / "README.md", mapping, args.force),
        render_template(TMPL_DIR / "skill_selection.example.json", root / "review_loop" / "skill_selection.example.json", mapping, args.force),
    ]

    for script_name in ("prompt_transport.py", "audit_dispatch.py", "run_loop.py", "probe_adapters.py", "run_dry_run.py"):
        actions.append(copy_script(SCRIPTS_DIR / script_name, root / "_tools" / script_name, args.force))

    if args.with_design_orch:
        actions.extend(create_design_orch(root, mapping, args.force))

    actions.append(ensure_gitignore(root))

    for line in actions:
        print(line)

    missing_base = [
        rel for rel in ("_tools/verify_stage.py", "decisions/active_spec.json", "tasks.yaml")
        if not (root / rel).exists()
    ]
    if missing_base:
        print("\nWARN: 检测到尚未初始化 offline-icm-harness 底座文件：" + ", ".join(missing_base))
        print("      请先运行 offline-icm-harness/scripts/init_harness.py 初始化单项目离线护栏。")

    print("\n下一步：")
    print(f"  1. 复制 contracts/model_selection_config.example.json -> contracts/model_selection_config.json，人工选定适配器并封签：")
    print(f"     python -I _tools/probe_adapters.py --seal-selection contracts/model_selection_config.json")
    print(f"  2. 运行无业务输入隔离探活并落盘探活报告：")
    print(f"     python -I _tools/probe_adapters.py --root . --selection contracts/model_selection_config.json --out _orch/04_audit/probe_report.json")
    print(f"  3. 将 config_sha256 与探活报告 SHA-256 绑定到 decisions/active_spec.json，随后跑自检：")
    print(f"     python -I _tools/run_dry_run.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
