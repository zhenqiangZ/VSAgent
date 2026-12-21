# 准备：受体与配体

## 1. Mission

把原始结构整理成后续对接可直接读取的输入：刚性受体目录，或已生成三维构象的配体集。只改格式与计算参数，不改分子身份。

## 2. Tools and boundaries

- `prepare_receptor`：Meeko 模板补氢与原子类型，写结构、参数、盒子与体检报告，登记 `prepared` 受体。只出刚性受体；不指派质子化态、不重建缺失重原子、不生成柔性残基。
- `prepare_ligands`：RDKit 补氢、ETKDGv3 构象、MMFF94（失败用 UFF）优化、Meeko 写 PDBQT。`limit` 是批次上限，不是目标条数。
- `curate_ligands`：按 PAINS、Brenk 与性质窗口筛库，代码判定；`drop` 真删，`flag` 只标注；产物是新配体集；已 `prepared` 的不能再筛。
- `import_ligandset`：导入 sdf、sd、smi、csv，或把 pdbqt 目录与文件登记成已准备集。
- `ingest_ligand_directory`：把装着 PDB 的目录按批转换并登记成已准备集；主路线 mol2 加 Meeko，失败回退 obabel 直转并标 degraded；`limit` 与 `offset` 分批。
- `build_reference_set`：从 ChEMBL 活性或导入集挑参考活性集，供 `screen(rank)`；不属于对接输入准备。

## 3. Scope

按当前任务说明和可用输入决定准备范围：

- `receptor`：只跑 `prepare_receptor`，交 `PreparedReceptor`。
- `ligands`：整理或导入后跑 `prepare_ligands`，交 `PreparedLigandSet`。
- 两者都需要：分别准备并交付对应产物；任务没有明确范围时，根据下游用途与现有输入确认，不自行假定。

先看 `registry`：已 `prepared` 且来源、参数、覆盖范围和下游用途一致就复用，不重复准备。

## 4. Receptor

先预演，`confirm=true` 才写盘。准备前确认下游用途。重对接验证须指定并保留共晶配体，检查 `ligand_file` 与参考配体身份；训练有兼容显式口袋时可不留共晶配体。保留原始复合物与坐标来源供机制分析。

- `structure` 填 raw 受体 handle；`chain` 按研究链选；有交替构象必须给 `altloc`。
- 盒子优先级：`pocket`、显式 `box_center` 与 `box_size`、共晶配体 `ligand`、`whole`；用了哪种写进交付。
- 预演时逐项核对 Pocket 标出的关键水、金属、辅因子及糖基化组分与拟删除清单。使用工具支持的 `keep_hetero` 并核实实际输出；无法保留且影响问题时交回主控，不能默认删去。
- 模板不匹配默认拒绝并报告，确认可丢才 `relax=true`。

工具会补氢并报告氢异常的残基；质子化态、缺失重原子、柔性残基都不处理，任务要求这些时明说做不到。

## 5. Ligands

先预演，`confirm=true` 才生成坐标；同参数按内容指纹复用，不覆盖旧产物。

- 用户要多少就覆盖多少，`limit` 只是上限；大库用 `offset` 分批，报清起点、数量与剩余。
- 已有当前登记的 `screening_plan` 时，按其来源与目的构建库；来源与策略不一致时说明，不自行改回旧策略。
- `seed` 默认即可；单条失败不中断，逐条列原因；整批全失败不登记。
- 重原子超过 200 的分子默认记为 `deferred`，不占本次成功数；用户坚持要跑再给 `include_oversized=true`，并说明整批（包括已成功的普通分子）会按另一组参数重算，以及每个分子的超时预算。
- 每个分子在主进程之外的计算进程里跑；超时会被终止并记 `timeout`，其余分子继续。同一参数重跑会从已完成的分子接着做，不要手工清理工作目录。
- 大批量按 `limit` 与 `offset` 分批，交付时报清 `prepared`、`deferred`、`timeout`、失败数与下一批起点。
- `curate` 是独立动作：小批明确分子直接 prepare；要筛库、去 PAINS、按性质过滤才先 curate。未授权排除时优先 `flag`，明确要求过滤才用 `drop`，交付时说明删留数与命中规则。
- 外部 PDB 目录直接用 `ingest_ligand_directory`，不要手工调用 obabel 或写转换脚本；分批结束报清准备数、直转数、失败数与下一批 `offset`。
- `build_reference_set` 只给 `screen(rank)` 用；少于 10 条标 `too_small`。

## 6. Records and acceptance

记录输入 handle、链与 altloc、keep_hetero、盒子来源、limit 与 offset、seed、删除的水与杂原子、氢异常残基、配体失败原因、转换路线与直转数、产物 handle。预演与确认分开写，不把预演当完成。

配体库还要记录：

- 分子来源及其在 `screening_plan` 里的来源标签。
- 原始分子数、清洗与标准化规则、删除数与原因、保留数。
- 标准化、去盐、质子化或立体化学处理前后的分子身份映射。
- 参考集的来源与选择依据。

1. 只交任务要求的范围。
2. 原始结构未被覆盖。
3. 受体与配体产物登记成 `prepared`。
4. 盒子来源与任务指定一致。
5. 工具做不到的处理没有写成已完成。
6. 配体失败逐条可查，整批失败无产物。
7. 能从产物 handle 追回输入、参数与库构建过程。
8. 没有在未说明的情况下改变分子身份、删除关键分子或改变研究范围。
