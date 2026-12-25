---
name: multi-agent-orchestrator
description: >-
  受控/高合规/攻坚项目的多 Agent 编排与工作流设计闭环（叠加在 offline-icm-harness 之上）：适用于需要多方背靠背盲设计、跨 CLI 封签探活或逐版本独立只读审计的受控任务；普通日常轻活的“架构师+Codex 写代码”请直接交由 `codex-worker` 处理，避免过度流程化。
---

# Multi-Agent Orchestrator (v1.2)

本 skill 叠加在 `offline-icm-harness` 单项目离线底座之上，负责**多 Agent 编排、跨 CLI 直连路由、背靠背盲设计与单任务独立只读审计**；单项目状态机、账本冷读、乐观锁与写入越界守卫继续由 `offline-icm-harness` 负责，不重复造轮子。

- 三模式架构、双轨契约字段规范、熔断与恢复手册见 [`references/orchestration-guide.md`](references/orchestration-guide.md)。
- 核心脚本（100% Python 标准库，支持 `python -I`）：
  - [`scripts/init_orchestration.py`](scripts/init_orchestration.py)：一键在项目中叠加编排目录、契约模板与调度脚本
  - [`scripts/probe_adapters.py`](scripts/probe_adapters.py)：配置规范 SHA-256 封签与无业务输入隔离探活
  - [`scripts/run_loop.py`](scripts/run_loop.py)：单任务 Worker + 确定性门禁 + 独立只读 Checker 调度壳
  - [`scripts/audit_dispatch.py`](scripts/audit_dispatch.py)：单任务按版本独立审计（兼容 Codex JSONL 与 CodeBuddy JSON）
  - [`scripts/prompt_transport.py`](scripts/prompt_transport.py)：4096 B 命令行参数上限与 `stdin` 传输、零反代拦截、薄提示词防剧透与治理校验
  - [`scripts/run_dry_run.py`](scripts/run_dry_run.py)：全隔离临时仓库回归自检套件

## 五步标准流程

### 1. 叠加初始化编排骨架（Bootstrap）
先确保目标项目已运行 `offline-icm-harness/scripts/init_harness.py`，再叠加编排层：
```bash
python -I "<SKILL_DIR>/scripts/init_orchestration.py" --root "<PROJECT_ROOT>" --project "<PROJECT_NAME>" --mode agy-strong --with-design-orch
```
- `--mode` 三选一：`agy-light`（`AGY轻闭环`）、`agy-strong`（`AGY强审计`）、`codex-cli`（`CODEX纯CLI`，宿主机 Python 调度壳直连本地 CLI，候选池不含 `agy`/`agycli`）。
- 自动将 `review_loop/runs/`、`config.local.json`、`state.json`、`review_blockers.md` 写入 `.gitignore`，禁止把历史运行态复制到新项目。

### 2. 人工选型、封签与无业务输入隔离探活（Select, Seal & Probe）
1. 复制 `contracts/model_selection_config.example.json` 为 `contracts/model_selection_config.json`，由人工明确选定启用的适配器子集、Worker/Checker 角色与显式模型（禁止依赖未声明默认模型），并封签规范哈希。候选池应显式记录读盘能力，独立 Checker 的封签角色配置使用 `agent_fs_capability: "readable"`：
   ```bash
   python -I _tools/probe_adapters.py --seal-selection contracts/model_selection_config.json
   ```
2. 执行**不含任何业务输入**的隔离探活并落盘报告（同时自动解析 Windows `.cmd/.bat` 启动器与拦截代理路由）：
   ```bash
   python -I _tools/probe_adapters.py --root . --selection contracts/model_selection_config.json --out _orch/04_audit/probe_report.json
   ```
3. 由人工将 `config_sha256` 与探活报告 `REPORT_SHA256` 写入 `decisions/active_spec.json` 的 `human_config_approval` 与 `adapter_probe` 后，业务阶段方可放行。

### 3. 工作流设计与背靠背盲稿（仅开放性架构/调研任务）
采用六段闭环：`定界(00_brief) -> 背靠背盲稿(01_blind_specs) -> 收敛与验尸(02_converge) -> 人工锁版(03_approval.json) -> 隔离干运行与独立审计(04_audit) -> 接受与换班`。
- 背靠背参与方一律遵循 **薄提示词约束（`templates/blind_design_prompt.md` + `prompt_transport.build_thin_prompt`）**：
  - 干净会话启动，薄提示词 ≤ 1024 字节，严禁倾倒主控对话历史或剧透先验答案/具体技术栈；
  - 可读盘代理只传相对路径指针，无读盘受限沙盒仅在文末附最小必需索引（≤ 4096 字节）；
  - 严禁读取 `blind_dir` 中其他参与方的盲稿或 `decisions/task_state.json`。

### 4. 单任务调度与独立只读审计（One Task, One Revision, Fresh Session）
1. 填写本机配置 `review_loop/config.local.json`（参考 `review_loop/config.example.json`，人工在 `review_loop/skill_selection.example.json` 确认逐角色技能，Checker 禁加载写入/浏览器技能）。
2. 执行单次调度（若 Worker 已由宿主子代理完成，加 `--skip-worker`；仅在 `worker.allow_resume: true` 且配置了 `worker.resume_command` 时可显式加 `--worker-resume` 用于 Worker 小修返工，Checker 永久禁 `resume`）：
   ```bash
   python -I _tools/run_loop.py --config review_loop/config.local.json --run-id <UNIQUE_RUN_ID> [--skip-worker | --worker-resume]
   ```
3. 调度器自动完成：仓库根串行写锁 -> 零遥测环境变量（默认 `CODEX_TELEMETRY=0` / `DO_NOT_TRACK=1`）-> 配置与探活治理校验 -> Worker 执行与脏工作树净增量 `net_delta.patch` 捕获 -> 确定性门禁 `verify_stage.py --stage all --task <ID>` -> 生成带逐文件 SHA-256 的 `audit_index.json` -> 通过 `stdin` 一次性投递固定指令与清单指针给新开的临时只读 Checker -> 校验单轮 JSON/JSONL、真实读盘取证、核查覆盖率与防漂移 -> 实时更新 `review_loop/live_status.json` 并发布 `review_loop/review_blockers.md` 与 `checker.cache_telemetry.json`。
4. 退出码语义：`0` = `APPROVED`（可交人工接受）；`1` = `CHANGES_REQUESTED`（修订后附 `previous_review` 与 `.diff`/`.patch` 另起新 run，且 `PASS` 项只能引用当前版本 `files`）；`2` = `HALTED`（阻断停机，含仓库写锁争用 `WRITE_LOCK_CONTENTION`，禁止发布裁决或复用旧 `PASS`）。

### 5. 全隔离回归验证与人工锁版（Verify & Approve）
每次修改编排脚本或契约后，运行隔离回归测试（纯临时仓库，不触碰正式状态）：
```bash
python -I _tools/run_dry_run.py
```
所有 `require_review: true` 的任务必须由人工复核裁决并显式执行 `--accept`，严禁模型自批。

## 核心红线与反借口清单

| 常见偷懒借口 | 硬性反驳（禁止妥协） |
| --- | --- |
| “把全量背景和我想好的参考清单塞给盲稿代理，省得它漏掉” | 先验剧透会破坏盲设计独立性；盲稿只发 ≤ 1024 B 薄提示词与路径指针，由脚本强制拦截剧透词。 |
| “上次审查只差一个小问题，直接 `resume` 旧会话顺便自动循环跑完” | 独立审计强制每个 revision 新开临时只读会话、单次交付不自动重试；复审通过 `previous_review` + `.diff` 参考并重验当前指纹。 |
| “本地 CLI 通过 `agycli` 或代理转发更快，先绕过去跑通再说” | 严禁 `codex -> agycli`、嵌套代理链和任何 HTTP/SOCKS 代理环境变量或参数；触发即 `HALT`，不自动重试。 |
| “只是临时跑一次，没必要先跑隔离探活或封签配置哈希” | `governance_mode: enforced` 下未封签或未通过探活门禁直接阻断；演练需显式声明 `advisory`。 |
| “Checker 没真正读盘但输出格式看起来是对的，先放行” | 除明确返回 `清单不可读` 外，缺少对清单或受控文件的有效只读取证、或调用桌面/浏览器 MCP 一律判阻断。 |
