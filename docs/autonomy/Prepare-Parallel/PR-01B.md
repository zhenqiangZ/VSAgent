# PR-01B　配体 API 与格式转换

阶段 1 · 独立计算接口　｜　原提案 L637–665、682–698、710–725　｜　可并行 PR-01A、PR-01C

## 对话框提示词 · 可直接复制

```text
PR-01B｜你是 VSAgent 的计算接口拆分负责人。目标是让单步处理可独立调用，避免每种需求新增工具。请在 /data2/work/zzq/project/VSAgent/ 对应的开发副本完整阅读随附的 PR-01B.md，先核对当前工作树和前置交付。以 01A 的公开字段为边界。拆分标准化、补氢、构象、优化、类型和导出接口，保留 prepare_molecule 标准组合的行为与失败分类。只做本单，遵守文件归属。移除本单已被替代的旧会话代码，保护现役数据及他人改动。证据写入 .probe/prepare/pr-01b/receipt.md。未测项如实列明，完成后暂停等验收，不提交、不推送、不发布。
```

## 交接条件和写入边界

先记录同一份工作树快照。01A 先交字段定义，其余可按下方约定用合成夹具并行，阶段结束必须换成真实类型。

**本单负责**　P/ligand.py、P/conversion.py。

**专用测试**　`tests/test_preparation_ligand.py`。若文件已有内容先读后补，不覆盖。下文所列其他测试仅作回归入口。

## 现有项目分析

D/ligand.py:149–205、301–432、1338–1465、3746 交织后端检查、组合处理与转换。3762、3804、3860 的对齐能力仍由 Mechanism 使用。

## 给执行者的详细指令

你是计算接口拆分负责人。让单步处理可独立调用，避免每种需求新增工具。首先用最小合成案例说明现状与期望的差距。逐步确认实际入口、调用方、异常出口和交付位置。若代码已变化，先用证据说明哪些问题已解决，避免重复搭建。测试依据是行为和边界，不能把函数存在、名称匹配或命令退出成功单独当作达标。

1. 以 01A 的公开字段为边界。拆分标准化、补氢、构象、优化、类型和导出接口，保留 prepare_molecule 标准组合的行为与失败分类。
2. 把转换可用性、实际执行、结果核验与替代记录分离。指定方法不可用时返回具体缺项。依赖按功能加载，缺少可选后端不影响普通读写。
3. 为调用者提供旧字段到新结果映射。对齐核心有其他调用者，先列引用并移交 02A，禁止同步双改 D/ligand.py。
4. **清理与保留**　新 API 中去掉工具说明、固定展示和自动登记。不要移除 align_ligands 或改动其角色归属。
5. **交接**　组合函数、异常类型和依赖探测接口交 02A、02C。

## 实施细节与接口依据

**包边界。** P/__init__.py 只定义公开导出与延迟解析。P 不导入 Tool、SessionLedger、UI、模型或审批。建议结果含 records、issues、counts、files、provenance，单条含 source_id、record_id、status、reason、output_refs。原始记录必须有可追踪去向，按源记录核对总数，派生记录另计。统一异常边界，缺可选依赖在用到该功能时报告。现有 D/products.py 中属于共享登记和路径的部分留在框架，通用原子写入可抽到双方依赖的中立模块，避免循环导入。

迁移：

```python
Cleaned
PrepItem
PreparedMolecule

canonicalize_smiles()
prepare_molecule()
embed_smiles()
```

进一步将当前 `prepare_molecule()` 里的操作拆分成：

```python
standardize_molecule()
add_hydrogens()
generate_conformer()
optimize_conformer()
assign_atom_types()
export_pdbqt()
```

允许 Agent 根据需求自由组合。

例如，用户只需要生成 SDF 三维构象时，程序不必调用 Meeko。

迁移：

```python
_preflight_conversion()
_pdbqt_problem()
_prepare_from_mol2()
_run_obabel()
_convert_pdb()
_pdb_sources()
```

将不同转换方法独立暴露，保留原有异常信息、回退方法和降级标记。

当一种转换方法执行失败时，Agent 能根据实际错误选择替代方法。

## 验收和回执

T02–04、T09。用替身验证仅转换时无无关导出调用，含同名文件不覆盖，失败记录可追踪，指定方法无静默替代。

建议按项目现有直接执行的测试脚本风格提供 `.venv/bin/python tests/test_preparation_ligand.py` 入口。先确认解释器和本项目测试约定，使用隔离 HOME 与临时登记表，严禁真实付费调用或向外部传输数据。分别记录改前、改后、异常与取消路径的证据。若本单不涉及某路径，写明原因。缺依赖或其他单阻塞时不得虚报通过。

在 `.probe/prepare/pr-01b/receipt.md` 写入基线与已有改动、改动文件和符号、删前删后引用、测试函数、命令、退出码、实测结果、证据路径、未测项、交接条件。使用 PASS、FAIL、BLOCKED、NOT RUN。若需改提示词，附实际组装消息中的出现位置与次数，脱敏处理。原文块只落到指定位置，开发指令与测试案例不进入产品。

**停止点**　只完成 PR-01B。向对话框回复本单结论、真正交付的文件、仍存风险与可解锁的后续任务。不得自行推进下一单，不提交、不推送、不安装、不发布。

## 共享约定

共享约定为新设计，落地后以已验收的公开签名为准。记录含 source_id、record_id、status、reason、output_refs；批量结果含 records、issues、counts、files、provenance。原始记录与派生结果分开计数，无法观察时标为 unknown。正式提交使用 path、kind、summary、parents、purpose、metadata，只有可信验证器可以赋予 prepared。复用记入 used_refs，新发布记入 produced_refs，普通用户文件通过 deliverables 核验。调用身份、路径根和授权来自运行时，不能让模型填写。

本单只读核对的仓库为 `/data2/work/zzq/project/VSAgent/`。A 指 vsagent/core/agent，D 指 A/domain，P 指拟建 vsagent/core/preparation。原提案基线 793651d，复核 HEAD a6904f1，工作树已有未提交修改。以接单时实际符号和差异为准，先记录 HEAD、分支、相关文件摘要和已有差异。不得按行号盲写。下文涉及其他单文件时仅作接口依据。

使用包含当前有效改动的独立开发副本。并行执行者不得在同一工作树直接合并或相互覆盖。无法取得同一快照时，在原目录按各单写入范围分开工作，共享文件串行交接。只在本单新增测试文件、独立临时目录及回执目录写证据。不得复制真实用户数据、密钥或正式登记表。不要回退别人的修改，不恢复已删除的 pocketcmp.py 或 survey.py。不要触碰受保护的 write-probe.txt。

不兼容旧会话。删除确认只服务旧会话的解析、别名、回退、迁移开关、重复实现及其专用测试，不留兼容壳。删除前核实调用、序列化、恢复、UI、作业协议和打包引用，记录删除依据。保留合法历史科研产物的读取、当前格式恢复、用户数据、现役作业协议与权限审计。不得删除断言掩盖回归。无权直接写入的旧逻辑列入对应责任单。
