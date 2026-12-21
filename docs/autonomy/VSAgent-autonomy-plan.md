# VSAgent 自主科研重构执行计划

2026-12-19 · 工作目录 /data2/work/zzq/project/VSAgent · 基线 0f5468378307c65ec3d5ec547c24f88f9e2cbbe4

目标是让 Agent 决定研究方法和表达方式，由程序管理编号、来源、真实依赖、授权和预算。下列相对路径默认以 vsagent/core/agent/ 为根。文件名为预期修改范围，已有同等能力时直接复用。每一阶段由 QoderCN 实现，主控复核差异、重跑测试，确认通过后再发下一阶段。

## 0　基线和保护

开始时已有 38 个修改文件，含 state/ledger.py、tools.py、roles/agents.toml。工作树差异和清单保存在 .probe/autonomy.1Rm9mVZi/。不覆盖、不提交、不回滚原修改。对每个涉及的已有文件先核对差异。使用 .venv/bin/python tests/test_agent.py --only 组名，记录 ledger、artifact-lifecycle、report-read、structured-acceptance 的原始表现。测试使用隔离工作区，不读取用户凭据和真实会话。

## 1　自由报告存储

新增 research/reporting.py 及独立离线测试。复用 state/ledger.py、已有 runs 写入和原子文件接口。保存标题、Markdown 原文，生成 research_report 类型 artifact，自动关联当前会话、角色、任务和时间。显式引用逐项验证，区分访问历史和支持证据。只通过当前登记表读取，不接收任意路径。失败不能留下可用的虚假登记。测试中文往返、同名不覆盖、失效或越权引用、写入失败、旧报告兼容。

## 2　注册工具和接入共享空间

在 domain/reporting.py、domain/all_tools.py、domain/__init__.py、roles/agents.toml、debug_tools.py 接入 save_report、读取和搜索能力。先复用 registry 和现有阅读工具，避免重复接口。检查角色写入范围、长文本分页、版本修订、上游来源。同步 tools/gen_tools_doc.py 与 docs/tools.md。执行工具注册、描述、预算、文档一致性检查和角色可见性测试。此阶段只调整必要的工具接口说明。

## 3　取消默认报告模板验收

修改 roles/templates.py、execution/projection.py、validators/acceptance.py、output_contract.py、gate.py、coverage.py 和 execution/repair.py 的相关分支。普通调研与机制咨询允许直接回答或自由报告。明确请求的文件、下游必需数据和正式采纳仍检查。domain/candidate_evaluation.py 与 state/adopt.py 保留旧 JSON 读取，禁止把自由文本当结构化证据。测试普通回答、明确交付缺失、旧报告采纳、无效引用、下游真实依赖和无格式重试。

## 4　可选规划与动态委派

核查 execution/loop.py 的首轮工具列表、调用守卫和重试，配合 planning/route_adapter.py、task_compiler.py、agent_router.py、stages.py 允许普通问题直接回答。保留旧任务恢复、明确约束和权限检查。在 execution/coordinator.py、dispatcher.py、scheduler.py、dependency.py、spawn.py 中复用现有调度能力，支持自然语言委派、同角色多任务、取消、追加和恢复。测试直接回答、显式规划、并发隔离、父级权限继承及重复执行保护。

## 5　状态、证据、记忆与资源

核对 execution/campaign_state.py、reports.py、state/hypothesis*.py、research/evidence_registry.py、research_workspace.py、permission.py、authorization.py、compute/。区分执行状态、用户需求完成度与科研解释。可选提取假设时保留原文位置和版本，未经核实不得采纳。共享预算按父任务累计，保留外发、覆盖和授权检查。验证取消、失败、证据冲突、输入变化和历史重载。

## 6　代码回归和评测

运行 tools/check_all.py、tests/test_smoke.py、tests/test_compute.py 及相关独立组，记录基线差异。新增离线评测，统计格式重试、工具调用、跨会话消耗、引用有效率和论断支持率。固定输入、模型、预算和初始状态，比较原版、仅自由报告、可选规划、动态协作。真实模型实验和付费调用另行安排。保留失败样例及未覆盖项目，禁止删除断言掩盖问题。

## 7　最后处理提示词

仅在代码验收后修改 dist/rules/agents/、dist/rules/stages/、roles/prompt.py 和 planning/intent_prompt.py。先主控、调研、机制，再检查其余角色。移除已由代码接管的手工编号、强制模板与固定步骤。专业方法改为按需建议，保留科学真实性、权限和证据要求。检查完整模型输入，重跑 rules、rules-tier、rules-split、route-intent 和全量回归。单独报告提示词变化的效果。

## 阶段交接记录

每阶段记录实际文件、行为变化、测试命令和退出码、已有失败、新增风险及下一步条件。不得批量放行后续阶段。保留历史接口直至下游兼容测试通过。本文为执行计划，实际完成情况以各阶段复核记录为准。
