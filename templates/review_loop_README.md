# 单任务独立审计运行说明

主控在调度前确定任务 ID、受控文件清单与核查标准。每个 `--run-id` 唯一。一次调用只执行一次 Worker（可选 `--skip-worker`）、确定性门禁和只读 Checker，不自动循环重试；修订后由主控另行发起新一次运行，预算由 `offline-icm-harness` 任务状态机统一管理。

## 配置与交付

- `verify_cmd`：固定绑定 `python -I _tools/verify_stage.py --stage all --task <TASK_ID>`。门禁失败或任务处于 `halted`/`accepted` 时直接停机。
- `governance_mode`：默认 `enforced`，要求校验 `contracts/model_selection_config.json` 规范 `config_sha256` 及 `decisions/active_spec.json` 中的已接受探活报告哈希；纯本地演练可设为 `advisory`。
- `checker.audit.files`：列出本次受控证据相对路径；`checks` 为检查 ID 到核查标准的映射。复审时同时设置 `previous_review` 与 `.diff` 路径，调度器会将其隔离到 `reference_files`，`PASS` 项只能引用当前版本 `files`。
- `checker.output_mode`：支持 `codex_jsonl_to_blockers`、`codebuddy_json_to_blockers` 或 `auto_json_to_blockers`（自动识别 Codex JSONL 与 CodeBuddy JSON），Worker 与 Checker 角色可按项目互换。
- 调度器在 `review_loop/runs/<run_id>/round-01/` 生成 `audit_index.json`、门禁日志、提示词与指纹。`stdin` 只发固定指令、任务版本与清单指针，写完立即关闭。
- 退出码：`0` = `APPROVED`，`1` = `CHANGES_REQUESTED`，`2` = `HALTED`（运行阻断，不发布裁决）。

## 遥测与守卫

- `checker.cache_telemetry.json` 记录核查覆盖率、`uncached_input_tokens`、`latency_ms`、`sandbox_warning_count`、`tool_call_count` 与 `read_evidence_calls`。
- 禁止调用桌面/浏览器 MCP 工具或执行写入命令；缺少用量或无合法只读取证（除非返回 `清单不可读`）时按阻断停机。
- 禁止命令行参数或环境变量中出现代理配置与嵌套 `agycli` 路由；参数超 4096 字节强制走 `stdin`。
