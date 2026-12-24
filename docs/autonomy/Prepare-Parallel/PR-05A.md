# PR-05A　工具退场与角色切换

阶段 5 · 工具切换与遗留清理　｜　原提案 L92–146、1692–1724　｜　可并行 PR-05B

## 对话框提示词 · 可直接复制

```text
PR-05A｜你是 VSAgent 的领域工具集成负责人。目标是完成六个旧工具的实际删除并确保每个保留工具都有合法归属。请在 /data2/work/zzq/project/VSAgent/ 对应的开发副本完整阅读随附的 PR-05A.md，先核对当前工作树和前置交付。先确认 02A 的 ingest 续作与 02B 私有依赖迁移。给出六类删除前后引用清单。保留对齐工具与科学 API，删除无人使用的 ToolSpec、run、渲染器、工厂和导入。只做本单，遵守文件归属。移除本单已被替代的旧会话代码，保护现役数据及他人改动。证据写入 .probe/prepare/pr-05a/receipt.md。未测项如实列明，完成后暂停等验收，不提交、不推送、不发布。
```

## 交接条件和写入边界

从 PR-04 候选版本出发。05A 修改注册和角色归属，05B 并行准备检查与迁移，收到 05A 后由 05B 统一合并验证。

**本单负责**　A/roles/agents.toml、D/all_tools.py、D/__init__.py、D/ligand.py、D/receptor.py、D/artifacts.py、其余旧工具调用的领域文件。

**专用测试**　`tests/test_prepare_toolset.py`。若文件已有内容先读后补，不覆盖。下文所列其他测试仅作回归入口。

## 现有项目分析

现有 python_worker 含 read、write、patch、bash、registry。Prepare 仍为 worker_ro 加十项。check_agents.py:100 起计入核心名单，147 严格要求全部工具有归属。

## 给执行者的详细指令

你是领域工具集成负责人。完成六个旧工具的实际删除并确保每个保留工具都有合法归属。首先用最小合成案例说明现状与期望的差距。逐步确认实际入口、调用方、异常出口和交付位置。若代码已变化，先用证据说明哪些问题已解决，避免重复搭建。测试依据是行为和边界，不能把函数存在、名称匹配或命令退出成功单独当作达标。

1. 先确认 02A 的 ingest 续作与 02B 私有依赖迁移。给出六类删除前后引用清单。保留对齐工具与科学 API，删除无人使用的 ToolSpec、run、渲染器、工厂和导入。
2. 同时启用配置与 registration，迁移四个状态工具到受控主控入口，检查真实权限、禁用配置与提示。不得仅把名字放入闲置档位以绕过工具归属检查。
3. 核对默认工具与嵌套会话工具差集，核对所有角色、CLI、恢复作业及真实登记。将变更交 05B 一次合入。
4. **清理与保留**　无旧会话转发模块、旧工具别名、空壳类、隐藏白名单或双写。D/ligand.py 仍有对齐消费者时保留必要部分。
5. **交接**　05B 接收候选清单和调用图后做统一检查，05A 不自行上线。

## 实施细节与接口依据

```toml
[agents.prepare]
core = "python_worker"
tools = ["grep", "job", "register_product"]
inputs = []
outputs = ["prepared_receptor", "prepared_ligand_set"]
prerequisites = []
limits = []
```

仅替换 Prepare 段。保留 python_worker 的五个基础工具及 Pocket 配置。将 invalidate_artifact、supersede_artifact、archive_artifact、revalidate_artifact 合入现有 core.orchestrator.tools，去重并保留原顺序。只有显式授权时才能实际变更状态。检查禁用项、真实注册和后端权限。角色清单 8 项，嵌套会话另有 finish_task。此配置片段由 05A 唯一写入。

| 当前工具 | 最终处理 | 迁移目标 |
|---|---|---|
| `prepare_receptor` | 删除 Tool 类 | `preparation/receptor.py` |
| `prepare_ligands` | 删除 Tool 类 | `preparation/ligand.py` |
| `curate_ligands` | 删除 Tool 类 | `preparation/curation.py` |
| `import_ligandset` | 删除 Tool 类 | `preparation/io.py` |
| `ingest_ligand_directory` | 删除 Tool 类 | `preparation/conversion.py` |
| `build_reference_set` | 删除 Tool 类 | `preparation/reference.py` |
| `invalidate_artifact` | 移出 Prepare | 共享状态管理模块 |
| `supersede_artifact` | 移出 Prepare | 共享状态管理模块 |
| `archive_artifact` | 移出 Prepare | 共享状态管理模块 |
| `revalidate_artifact` | 移出 Prepare | 共享状态管理模块 |

对于后四个工具，建议由 Principal 在明确授权下协调，避免 Prepare 在处理输入时自行改变整个研究任务的产物状态。

|清理对象|删除前必须满足|
|---|---|
|D/receptor.py:1053，D/ligand.py:1517,1868,2407,3108,3515|六个类的标准行为均有独立 API 测试，ingest 恢复不实例化旧类，其他消费者没有私有导入。随类删除 ToolSpec、run 和仅服务这些类的渲染。保留有效异常与质量数据。|
|D/all_tools.py:54 起，D/ligand.py:4083|同时删除 receptor 的模块导入与 MODULES 项，保留 alignment，注册 registration，保留 artifacts 与 script_artifact 的现役职责。验证 all_names、角色归属与生成文档一致。|

## 验收和回执

六个旧入口在实际注册表与模型工具中均为零。Prepare 8 个业务能力，嵌套默认另有 finish_task。状态变更必须有明确批准。

建议按项目现有直接执行的测试脚本风格提供 `.venv/bin/python tests/test_prepare_toolset.py` 入口。先确认解释器和本项目测试约定，使用隔离 HOME 与临时登记表，严禁真实付费调用或向外部传输数据。分别记录改前、改后、异常与取消路径的证据。若本单不涉及某路径，写明原因。缺依赖或其他单阻塞时不得虚报通过。

在 `.probe/prepare/pr-05a/receipt.md` 写入基线与已有改动、改动文件和符号、删前删后引用、测试函数、命令、退出码、实测结果、证据路径、未测项、交接条件。使用 PASS、FAIL、BLOCKED、NOT RUN。若需改提示词，附实际组装消息中的出现位置与次数，脱敏处理。原文块只落到指定位置，开发指令与测试案例不进入产品。

**停止点**　只完成 PR-05A。向对话框回复本单结论、真正交付的文件、仍存风险与可解锁的后续任务。不得自行推进下一单，不提交、不推送、不安装、不发布。

## 共享约定

共享约定为新设计，落地后以已验收的公开签名为准。记录含 source_id、record_id、status、reason、output_refs；批量结果含 records、issues、counts、files、provenance。原始记录与派生结果分开计数，无法观察时标为 unknown。正式提交使用 path、kind、summary、parents、purpose、metadata，只有可信验证器可以赋予 prepared。复用记入 used_refs，新发布记入 produced_refs，普通用户文件通过 deliverables 核验。调用身份、路径根和授权来自运行时，不能让模型填写。

本单只读核对的仓库为 `/data2/work/zzq/project/VSAgent/`。A 指 vsagent/core/agent，D 指 A/domain，P 指拟建 vsagent/core/preparation。原提案基线 793651d，复核 HEAD a6904f1，工作树已有未提交修改。以接单时实际符号和差异为准，先记录 HEAD、分支、相关文件摘要和已有差异。不得按行号盲写。下文涉及其他单文件时仅作接口依据。

使用包含当前有效改动的独立开发副本。并行执行者不得在同一工作树直接合并或相互覆盖。无法取得同一快照时，在原目录按各单写入范围分开工作，共享文件串行交接。只在本单新增测试文件、独立临时目录及回执目录写证据。不得复制真实用户数据、密钥或正式登记表。不要回退别人的修改，不恢复已删除的 pocketcmp.py 或 survey.py。不要触碰受保护的 write-probe.txt。

不兼容旧会话。删除确认只服务旧会话的解析、别名、回退、迁移开关、重复实现及其专用测试，不留兼容壳。删除前核实调用、序列化、恢复、UI、作业协议和打包引用，记录删除依据。保留合法历史科研产物的读取、当前格式恢复、用户数据、现役作业协议与权限审计。不得删除断言掩盖回归。无权直接写入的旧逻辑列入对应责任单。
