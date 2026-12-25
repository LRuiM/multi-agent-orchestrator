# Multi-Agent Orchestrator 参考手册

本手册记录三模式编排、双轨契约、独立只读审计契约、Windows CLI 适配与熔断恢复细则，供 `SKILL.md` 按需展开阅读。

---

## 1. 三种编排模式选型

| 模式 | 模式 ID | 调度宿主 | 调用链 | 候选池限制 | 推荐场景 |
| --- | --- | --- | --- | --- | --- |
| `AGY轻闭环` | `option_a_agy_light_loop` | Antigravity | `agy -> exactly-one-direct-adapter` | 含 `agy`（禁止 `agycli`） | 边界清晰的单任务快速闭环 |
| `AGY强审计` | `option_b_agy_strong_audit` | Antigravity | `agy -> exactly-one-direct-adapter` | 含 `agy`（禁止 `agycli`） | 复杂架构、背靠背盲设计、高风险合规项目 |
| `CODEX纯CLI` | `option_c_codex_pure_cli` | 宿主机 Python 调度壳（沙盒外） | `python-scheduler -> exactly-one-direct-local-cli` | **严禁含 `agy` / `agycli`** | 纯终端多 CLI 编排，规避大模型沙盒内嵌套拉子进程 |

**通用路由不变量**：
- 每次调用只允许一跳直连一个已批准的适配器，禁止嵌套委托与 HTTP/SOCKS 反代链。
- `prompt_transport.reject_proxy_chain()` 同时扫描命令参数、解析后的可执行路径与环境变量（`HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`/`CURL_PROXY`/`GRPC_PROXY`）。

---

## 2. 六段式工作流设计闭环

当项目需要先设计“下游执行工作流”再进入业务执行时，物理分离为**阶段 1（工作流设计目录）**与**阶段 2（下游业务目录）**：

1. **定界（`_orch/00_brief.md` + `decisions/active_spec.json`）**：明确目标、红线与完成判据。
2. **背靠背盲设计（`_orch/01_blind_specs/*_raw.md`）**：多方独立从干净会话产出方案，使用 `templates/blind_design_prompt.md` 与 `prompt_transport.build_thin_prompt()` 防上下文倾倒和先验剧透。
3. **收敛与事前验尸（`_orch/02_converge/`）**：整理 `diff_matrix.md`、`premortem.md`（列出致死假设 `H1/H2` 与替代路线）与 `FINAL_PLAN.md`。
4. **人工锁版（`_orch/03_approval.json`）**：人工裁决开放分歧并将审批绑定到 `FINAL_PLAN.md` 的 `plan_sha256`；锁版后方案修改必须重新审批。
5. **契约与隔离干运行（`contracts/` + `_orch/04_audit/`）**：补齐 Markdown + JSON 双轨下游契约，在独立临时 Git 仓库运行 `_tools/run_dry_run.py` 并通过独立只读审计。
6. **接受与换班（`HANDOFF.md`）**：下游项目必须另建独立根目录，**只复制契约、模板与脚本，绝不复制 `task_state.json`、`review_loop/runs/`、`state.json` 和 `config.local.json`**。

---

## 3. 治理门禁配置（`decisions/active_spec.json`）

在 `governance_mode: "enforced"`（默认）下，`run_loop.py` 启动前强制核验以下字段：

```json
{
  "human_config_approval": {
    "model_selection_config_sha256": "<probe_adapters.py --seal-selection 输出的哈希>",
    "business_traffic_allowed": true
  },
  "adapter_probe": {
    "overall_status": "PASS",
    "accepted": true,
    "report_path": "_orch/04_audit/probe_report.json",
    "report_sha256": "<probe_adapters.py 输出的 REPORT_SHA256>"
  }
}
```

- 任一哈希不匹配、探活未 `accepted` 或 `business_traffic_allowed` 为 `false`，调度器直接返回退出码 `2`（`HALTED`）。
- 仅在纯本地无审批演练时可将 `review_loop/config.local.json` 中的 `"governance_mode"` 显式设为 `"advisory"`。

---

## 4. 单任务独立审计契约（`audit_dispatch.py`）

- **单次交付**：每次运行先执行 `verify_stage.py --stage all --task <ID>`，门禁通过后生成 `audit_index.json`（含 `task_id`、`revision`、`checks`、`gate_evidence`、`files` 及其 SHA-256，复审另含 `reference_files`）。
- **语义化 CLI 校验**（不写死特定推理档位或参数顺序，支持 Worker/Checker 互换）：
  - **Codex CLI**：必须含 `exec`、`--ephemeral`、`--no-subagents`、`--json`、只读沙盒（`--sandbox read-only` / `-s read-only` / `-c sandbox_mode="read-only"`）及单个显式 `-m/--model`；禁止 `resume` 与任何写权限/跳过审批参数。
  - **CodeBuddy CLI**：必须含 `-p`/`--print`、`--output-format json`、`--no-session-persistence` 及只读工具策略；禁止 `--resume`/`--continue`。
- **可插拔输出解析**：`output_mode` 支持 `codex_jsonl_to_blockers`、`codebuddy_json_to_blockers`、`auto_json_to_blockers`。
- **真实读盘取证与防伪造**：
  - 既支持逐文件读取（`Get-Content`/`cat`/`rg`/`git diff`/`git show` 等），也支持先读 `audit_index.json` 再批量遍历读取的 Python 脚本；
  - 严禁纯 `echo` 伪造、任何写命令、或桌面/浏览器 MCP（`cua_repl`、`chrome-devtools`、`playwright`、`computer-use` 等）。
- **适配器读盘能力与沙盒权限**。候选池的 `agent_fs_capability` 取 `readable` 或 `sandbox_no_fs`，由实际部署环境确认。独立 Checker 需要在只读权限下读取清单及证据，已封签 Checker 角色若声明能力则必须为 `readable`。既有封签缺少该字段时，逐次读盘证据校验仍生效，下次重新封签补录。`sandbox_no_fs` 的盲稿参与方可使用最小索引，独立审计仍需要自主读盘。
- **Codex 只读配置**。使用配套版本的 CLI 和运行组件。新建示例使用 `-c mcp_servers={}` 关闭继承的 MCP，项目选择具体模型、路径和版本后按该配置探活。
- **复审引用隔离**：`previous_review` 与 `.diff`/`.patch` 仅存于 `reference_files`，`PASS` 行只允许引用当前版本 `files` 中的路径。
- **审中防漂移**：Checker 返回后复查 `audit_index.json`、当前 `revision`、`files` 与 `reference_files` 的 SHA-256；若审计期间文件发生变更，立即拒绝发布裁决。
- **v1.1 工程护栏增强**：
  - **净增量补丁（Net-Delta Patch）**：非 `--skip-worker` 调度在 Worker 运行前记录工作树基线，运行后剥离既有脏改动，仅提取本轮净增量落盘为 `round-01/net_delta.patch` 与 `net_delta_summary.json`。
  - **仓库根串行写锁**：通过 `RepoWriteLock`（Windows `msvcrt.locking` / POSIX `fcntl.flock`）对 `.git/mao_write.lock`（或 `review_loop/.write.lock`）加非阻塞排他锁；并发争用直接返回 exit 2（`WRITE_LOCK_CONTENTION`）且不覆写进行中的全局状态。
  - **默认零遥测**：`build_safe_subprocess_env()` 默认注入 `CODEX_TELEMETRY=0` 与 `DO_NOT_TRACK=1`，不修改 `~/.codex/config.toml`。
  - **阶段心跳与受控 Worker 返工**：全程原子更新 `review_loop/live_status.json` 供外部只读面板监控；仅当同时配置 `worker.allow_resume: true` + `worker.resume_command` 并显式传 `--worker-resume` 时允许 Worker 返工，R-018 盲稿与独立 Checker 永久禁止 `resume`。

---

## 5. Windows 适配与排障

- **`.cmd`/`.bat` 启动器与 `stdin`**：Windows 下通过 npm 全局安装的 CLI（如 `codebuddy.cmd`、`codex.cmd`）无法稳定透传多行 `stdin`。`prompt_transport.resolve_executable_command()` 会自动尝试解析 `.cmd` 包装器并解包为直连 `[node, <cli.js>]` 或原生 `.exe`；若遇到自定义批处理无法解包，请运行 `probe_adapters.py --dry-resolve-only` 查看并填入直连路径。
- **超长提示词防截断**：任何超过 `4096` 字节的提示词在 `arg` 模式下会主动 `HALT`，必须改用 `prompt_transport: "stdin"`（或 `"auto"`），规避 Windows `CreateProcess` 命令行长度限制（`[WinError 206]`）。
- **故障恢复**：`run_loop.py` 退出码 `2` 表示运行阻断，原始日志与截断预览保留在 `review_loop/runs/<run_id>/round-01/`，且旧 `review_loop/review_blockers.md` 已被移至 `previous_review_blockers.md` 防止误复用到历史 `PASS`。排查修复后使用新的 `--run-id` 重新发起即可。
