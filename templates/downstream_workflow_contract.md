# {{PROJECT_NAME}} 下游工作流契约

> 生成日期：{{DATE}}  
> 本契约采用 **Markdown 主文档 + JSON manifest 双轨制**：
> - 人类可读主文档：`contracts/downstream_workflow_contract.md`
> - 机器可校验清单：`contracts/downstream_workflow_manifest.json`

## 0. 编排模式（三模式并存，按项目自选）

| 模式 | 模式 ID | 主控 / 调度壳 | 调用链 / 启动方式 | 适用场景 |
| --- | --- | --- | --- | --- |
| **`AGY轻闭环`** | `option_a_agy_light_loop` | Antigravity（`agy`） | `agy -> exactly-one-direct-adapter`（`direct_child_process_from_agy`） | 简单、边界清晰的单任务验证 |
| **`AGY强审计`** | `option_b_agy_strong_audit` | Antigravity（`agy`） | `agy -> exactly-one-direct-adapter`（`direct_child_process_from_agy`） | 复杂架构决策、高风险合规交付 |
| **`CODEX纯CLI`** | `option_c_codex_pure_cli` | 宿主机轻量 Python 调度脚本（沙盒外） | `python-scheduler -> exactly-one-direct-local-cli`（`external_python_cli`） | 终端多 CLI 编排、不依赖桌面宿主、规避沙盒嵌套限制 |

- 当前项目选定模式：`{{ORCHESTRATION_MODE}}`

## 1. 目标与完成条件

- `objective`：`<填写本项目工作流要达成的明确目标>`
- `in_scope`：`<填写受控范围内的阶段与产物>`
- `out_of_scope`：`<填写明确排除的外部系统、敏感数据或下游发布动作>`
- `completion_condition`：`<填写所有任务 accepted 与人工批准的客观判据>`

## 2. 角色与决策权

| 角色 | 可读路径 | 可写路径 | 可批准状态 | 禁止批准 |
| --- | --- | --- | --- | --- |
| 主控 / 调度器 | 全部受控输入与状态摘要 | `decisions/`、`_orch/`、`review_loop/` | 无（仅调度与汇总） | `reviewed`、`accepted` |
| Worker（执行方） | 当前任务输入与 L0/L1 路径 | 当前任务 `write_scopes` | 无 | 自身产出 |
| 独立只读 Checker | 固定版本 `audit_index.json` 所列受控文件 | 无（仅 stdout 裁决） | `reviewed`（仅出具裁决） | `accepted` |
| 人工批准人 | 锁版方案、探活报告、独立审查汇总 | `_orch/03_approval.json`、配置审批与裁决账本 | `accepted`、熔断恢复 | 委托给生成模型 |

## 3. 受控输入与来源

- 来源注册表路径：`<例如 inputs/source_registry.json>`
- 来源不可变与哈希规则：`<例如 SHA-256 绑定，源变更触发 revision 失效>`
- 定位格式：`<例如 相对路径#行号或锚点>`
- 候选输入与批准输入的状态边界：`<未经人工批准的候选来源不得进入正式产物>`

## 3.1 模型适配器候选池与隔离探活

项目读取 `contracts/model_adapter_pool.json` 作为候选适配器登记表，并由人工在 `contracts/model_selection_config.json` 中选择启用子集、计算规范 `config_sha256` 并批准。

- **隔离探活前置**：运行 `python -I _tools/probe_adapters.py` 对已选适配器执行**不含业务输入**的隔离探活，落盘探活报告并绑定 SHA-256 到 `decisions/active_spec.json` 后，业务流量方可放行。
- **一跳直连与零反代**：每次调度只允许直连一个已批准的本地 CLI 或宿主子代理；严禁任何 HTTP 反代链、`codex -> agycli` 或嵌套代理委托。路由违规立即 `halted`，禁止自动重试绕过。
- **角色可互换**：Worker 与 Checker 均可按项目配置指定不同 CLI 适配器（如 Codex、CodeBuddy 或宿主原生子代理），严禁静默回退到未声明的默认模型。

## 3.2 独立只读审计与背对背盲设计约束

- **单任务按版本独立审计**：每个 revision 新开一次临时只读会话（`session_resume: false`），主控仅通过 `stdin` 一次性交付固定指令和 `audit_index.json` 指针（含逐文件 SHA-256 与门禁日志）。Checker 自主读盘取证，复审时旧裁决与 `.diff` 仅作为 `reference_files`，`PASS` 项必须引用当前版本 `files`。
- **背对背盲设计薄提示词**：盲稿参与方从干净会话启动，只收薄提示词（≤ 1024 字节），严禁倾倒主控对话历史或剧透先验答案清单；能读盘的代理只传路径指针，无读盘能力的受限沙盒仅在文末附加最小必需索引（≤ 4096 字节）。
- **技能人工选择**：运行前由人工在 `review_loop/skill_selection.example.json`（或其本地副本）明确选择各角色加载的技能，Checker 默认不加载写入型或浏览器技能。

## 4. 阶段契约

| 字段 | 要求 |
| --- | --- |
| `stage_id` | 稳定阶段 ID |
| `inputs` | 路径与前置状态条件 |
| `outputs` | 产物路径与结构 |
| `write_scopes` | 允许写入的相对路径前缀 |
| `verify_cmd` | 确定性脚本校验命令（禁止自引用 `verify_stage.py`） |
| `review_required` | 是否需要独立只读审查及结论首行前缀 |
| `failure_state` | `red`（可预算内修复）或 `halted`（立即停机上报人工）条件 |
| `handoff` | 下一会话的 L0 冷读路径指针 |

## 5. 版本、乐观锁与失效规则

- 状态模型见 `contracts/state_machine.json`（全小写 8 状态：`pending`、`authored`、`green`、`reviewed`、`accepted`、`red`、`changes_requested`、`halted`）。
- 任何已过审或已接受产物的变更均触发 `revision + 1`，历史审查与接受状态立即失效。
- 达 `max_attempts`、路由违规、审查不可用或输出格式损坏时立即进入 `halted`，必须人工显式放行方可继续。

## 6. 审查与发布边界

- **动态独立审查维度**：不硬编码固定审查维度，由主分配器按当前任务风险动态确定（默认参考：架构完整性、可运行性、契约与证据边界）。
- **最小证据要求**：逐项输出 `- ID | PASS/FAIL | 清单内路径#位置 | 发现与证据 | 核查标准 | 修改要求或 —`。
- **导出边界**：本工作流产物导出至外部组织审批/发布系统前，必须完成所有任务的确定性门禁、独立审计与人工哈希绑定批准。
