# PR-05B　框架清理和合并核查

阶段 5 · 工具切换与遗留清理　｜　原提案 L1660–1741　｜　可并行 PR-05A

## 对话框提示词 · 可直接复制

```text
PR-05B｜你是 VSAgent 的跨模块集成负责人。目标是消除残余硬编码，把接口、配置、提示词与工具注册作为一个可运行版本核验。请在 /data2/work/zzq/project/VSAgent/ 对应的开发副本完整阅读随附的 PR-05B.md，先核对当前工作树和前置交付。并行准备分类检索与测试迁移。按调用、授权、展示、协议、第三方程序名分类，逐条注明处置。既有测试保留真实约束，将专用入口断言换为公开 API 和交付结果断言。只做本单，遵守文件归属。移除本单已被替代的旧会话代码，保护现役数据及他人改动。证据写入 .probe/prepare/pr-05b/receipt.md。未测项如实列明，完成后暂停等验收，不提交、不推送、不发布。
```

## 交接条件和写入边界

从 PR-04 候选版本出发。05A 修改注册和角色归属，05B 并行准备检查与迁移，收到 05A 后由 05B 统一合并验证。

**本单负责**　A/execution/loop.py、A/permission.py、A/state/event_log.py、工具检查脚本、生成文档、README、现有综合测试、dist/AGENTS.md。

**专用测试**　`tests/test_prepare_integration.py`。若文件已有内容先读后补，不覆盖。下文所列其他测试仅作回归入口。

## 现有项目分析

state/event_log.py:435、tools/check_prefix.py:84 仍有旧展示名。loop.py:162–198 和 4079 涉及计数与执行。旧名称也见于调试、样例、测试与计算作业协议。

## 给执行者的详细指令

你是跨模块集成负责人。消除残余硬编码，把接口、配置、提示词与工具注册作为一个可运行版本核验。首先用最小合成案例说明现状与期望的差距。逐步确认实际入口、调用方、异常出口和交付位置。若代码已变化，先用证据说明哪些问题已解决，避免重复搭建。测试依据是行为和边界，不能把函数存在、名称匹配或命令退出成功单独当作达标。

1. 并行准备分类检索与测试迁移。按调用、授权、展示、协议、第三方程序名分类，逐条注明处置。既有测试保留真实约束，将专用入口断言换为公开 API 和交付结果断言。
2. 收到 05A 后统一核对 04A、04B、05A 与本单变更。在新计量有效后移除旧工具名，核对 check_agents、check_tool_descriptions、check_prefix 与文档生成逻辑。
3. 在隔离集成副本生成 docs/tools.md，检查只发生预期差异。完整执行启动和角色检查，再交 06 阶段。
4. **清理与保留**　删除仅服务旧会话的解析、回退、双写、旧文案及专属测试。保留 compute/worker.py 的作业类型语义和有效历史产物读取。
5. **交接**　交唯一集成快照标识、生成文档差异和删除记录给 06A、06B。

## 实施细节与接口依据

|清理对象|删除前必须满足|
|---|---|
|D/receptor.py:1053，D/ligand.py:1517,1868,2407,3108,3515|六个类的标准行为均有独立 API 测试，ingest 恢复不实例化旧类，其他消费者没有私有导入。随类删除 ToolSpec、run 和仅服务这些类的渲染。保留有效异常与质量数据。|
|D/all_tools.py:54 起，D/ligand.py:4083|同时删除 receptor 的模块导入与 MODULES 项，保留 alignment，注册 registration，保留 artifacts 与 script_artifact 的现役职责。验证 all_names、角色归属与生成文档一致。|
|permission.py、loop.py、state/event_log.py:435、templates.py|去掉六个入口相关的审批映射、展示名、旧确认点与计量分支。保留 worker 作业标识以及实际第三方程序名。|
|其他引用|逐个复核 D/analysis、corpus、docking_setup、pockets、preprocess、structure、admet、sar、pharmacophore；区分用户错误文案、实际调用、历史数据字段和第三方名称。|
|开发与测试|检查 debug_tools.py、tools/check_prefix.py:84、seed_three_states.py、gen_tools_doc.py、check_tool_descriptions.py、tests/test_agent.py、test_smoke.py、test_rt4_delivery.py。替换旧工具夹具，保留原行为断言；更新 dist/AGENTS.md、docs/tools.md、两个 README。|

不迁移旧会话，不新增双写或旧解析器。T19 仍保留，验证的是合法历史文件和科研对象。不要删除旧工作目录、安装包、登记记录和受保护文件。撤回时以独立开发分支上的变更单元为界，恢复上一可运行版本，保留新增产物及来源，不重置共享工作树。若权限或正式交接验收失败，不启用新版角色。

| 文件 | 修改内容 |
|---|---|
| `dist/AGENTS.md` | 更新角色说明、输入依赖和共享状态归属 |
| `roles/prompt.py` | 移除固定制备操作描述，增加 API 发现说明 |
| `tools/check_tool_descriptions.py` | 检查新增登记工具及移除旧工具要求 |
| `tools/gen_tools_doc.py` | 根据新注册表生成文档 |
| `docs/tools.md` | 重新生成 |
| `tests/test_agent.py` | 修改旧工具名称、授权和交付断言 |
| `vsagent.spec` | 检查新包、CLI 及参考文件打包 |
| `README.md` | 更新 Prepare 自主计算说明 |
| `README_CN.md` | 同步中文说明 |

## 验收和回执

角色无孤儿工具、无未注册调用、无无效文案，原有下游和作业身份不变。对比真实角色清单而非只查字符串。

建议按项目现有直接执行的测试脚本风格提供 `.venv/bin/python tests/test_prepare_integration.py` 入口。先确认解释器和本项目测试约定，使用隔离 HOME 与临时登记表，严禁真实付费调用或向外部传输数据。分别记录改前、改后、异常与取消路径的证据。若本单不涉及某路径，写明原因。缺依赖或其他单阻塞时不得虚报通过。

在 `.probe/prepare/pr-05b/receipt.md` 写入基线与已有改动、改动文件和符号、删前删后引用、测试函数、命令、退出码、实测结果、证据路径、未测项、交接条件。使用 PASS、FAIL、BLOCKED、NOT RUN。若需改提示词，附实际组装消息中的出现位置与次数，脱敏处理。原文块只落到指定位置，开发指令与测试案例不进入产品。

**停止点**　只完成 PR-05B。向对话框回复本单结论、真正交付的文件、仍存风险与可解锁的后续任务。不得自行推进下一单，不提交、不推送、不安装、不发布。

## 共享约定

共享约定为新设计，落地后以已验收的公开签名为准。记录含 source_id、record_id、status、reason、output_refs；批量结果含 records、issues、counts、files、provenance。原始记录与派生结果分开计数，无法观察时标为 unknown。正式提交使用 path、kind、summary、parents、purpose、metadata，只有可信验证器可以赋予 prepared。复用记入 used_refs，新发布记入 produced_refs，普通用户文件通过 deliverables 核验。调用身份、路径根和授权来自运行时，不能让模型填写。

本单只读核对的仓库为 `/data2/work/zzq/project/VSAgent/`。A 指 vsagent/core/agent，D 指 A/domain，P 指拟建 vsagent/core/preparation。原提案基线 793651d，复核 HEAD a6904f1，工作树已有未提交修改。以接单时实际符号和差异为准，先记录 HEAD、分支、相关文件摘要和已有差异。不得按行号盲写。下文涉及其他单文件时仅作接口依据。

使用包含当前有效改动的独立开发副本。并行执行者不得在同一工作树直接合并或相互覆盖。无法取得同一快照时，在原目录按各单写入范围分开工作，共享文件串行交接。只在本单新增测试文件、独立临时目录及回执目录写证据。不得复制真实用户数据、密钥或正式登记表。不要回退别人的修改，不恢复已删除的 pocketcmp.py 或 survey.py。不要触碰受保护的 write-probe.txt。

不兼容旧会话。删除确认只服务旧会话的解析、别名、回退、迁移开关、重复实现及其专用测试，不留兼容壳。删除前核实调用、序列化、恢复、UI、作业协议和打包引用，记录删除依据。保留合法历史科研产物的读取、当前格式恢复、用户数据、现役作业协议与权限审计。不得删除断言掩盖回归。无权直接写入的旧逻辑列入对应责任单。
