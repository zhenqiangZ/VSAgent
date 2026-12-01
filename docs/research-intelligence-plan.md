# Research 情报角色改造方案

> 方案稿，2026-11-26。现行职责见 `ten-agent-design.md` §2；本文写 research 的改造目标、工具与交付，尚未实施。

## 1 目标与边界

Research 的输入可能是蛋白名称、UniProt 编号或 PDB 编号。它要交回三类情报：

1. **靶点情报**：身份、功能、定位、疾病、可成药性、临床与安全性。
2. **口袋情报**：有哪些口袋、位置、关键残基、共晶配体类型、证据等级与置信度；没有指定口袋时，给出一份口袋总览，并写清每一行的来源。
3. **活性配体情报**：按蛋白层级与口袋层级给出已知活性配体集，保留活性类型与出处。

Research 不做的事：

- 不取结构坐标，不计算口袋，不对接，不做类似物扩展。
- 不替用户选定正式口袋或正式受体。
- 不把模型先验写成数据库记录或实验事实。
- 不把相似靶点的口袋直接搬给目标靶点。

结构获取、口袋计算与当前受体选择仍归 `pocket`；配体扩展、SAR 与类似物枚举仍归 `ligand`。

## 2 工具清单

Research 缩到 12 件工具：11 件检索与登记，另加 1 件只写报告的 `submit_dossier`。

### 2.1 合并与删除

| 现有工具 | 处理 | 结果 |
| --- | --- | --- |
| `check_druggability` + `disease_targets` | 合并 | `target_profile`：`target` 与 `disease` 二选一 |
| `search_actives` + 计划中的 `search_pocket_actives` | 合并 | `search_actives` 增加可选 `pocket` |
| `search_literature` + `read_fulltext` | 合并 | `literature`：`action=search` 或 `read` |
| `import_documents` + `search_corpus` + `read_source` | 合并 | `corpus`：`action=import`、`search`、`read` |
| `search_web` + `fetch_webpage` | 合并 | `web`：`action=search` 或 `fetch` |
| research 中的 `search_pdb` | 删除 | 结构清单由 `target_lookup` 给；口袋条目由 `search_pocket_information` 给；`search_pdb` 留在 `pocket` |
| `target_lookup` | 保留 | 身份解析，扩展 PDB 与 Ensembl |
| `search_pocket_information` | 保留并扩展 | 模型先验口袋总览与五列表格 |
| `fetch_compound` | 保留 | 单化合物画像；与活性集输出形状不同 |
| `registry` / `add_evidence` / `workspace` | 保留 | 登记表、证据分级、对象登记各管一件事 |
| `submit_dossier` | 新增 | 校验并写入结构化报告，登记 artifact |

### 2.2 角色名单

```toml
[agents.research]
core = "worker_ro"
tools = [
    "target_lookup", "target_profile",
    "search_pocket_information",
    "search_actives", "fetch_compound",
    "literature", "corpus", "web",
    "submit_dossier",
]
```

`worker_ro` 提供 `registry`、`add_evidence`、`workspace`，共 12 件。

`submit_dossier` 只写报告目录，不改科研对象与登记表条目，因此 research 的 `PERMISSIONS` 仍保持 `read`。

### 2.3 合并后的参数形状

`target_profile`：

```json
{"target": "EGFR"}
{"disease": "lung adenocarcinoma"}
```

两个参数互斥，至少给一个。靶点方向返回身份、功能、疾病、可成药性、临床与安全性；疾病方向返回候选靶点。

`search_pocket_information`：

```json
{"target": "P00533"}
```

只查模型先验，不提供数据库或结构检索分支。

`search_actives`：

```json
{"accession": "P00533"}
{"accession": "P00533", "pocket": "pocket:target:P00533:ATP"}
```

不带 `pocket` 时走蛋白层级；带 `pocket` 时只把有实验结构或数据库位点支持的配体放进口袋层级，其余留在蛋白层级并标 `pocket_unassigned`。

`literature`、`corpus`、`web` 都以 `action` 区分检索与读取：

- `literature`：`search` 查 PubMed 或 Europe PMC，`read` 取全文或分页。
- `corpus`：`import` 收文件路径，`search` 检索本地语料，`read` 按引用号与页码读原文。
- `web`：`search` 联网检索，`fetch` 抓单页。

## 3 口袋情报

### 3.1 唯一来源

`search_pocket_information` 只问模型先验，不查 UniProt、PDBe 或文献。所有口袋条目的证据类别都是 `inference`，只留在 `pocket_intel` artifact 的 `prior` 段，不登记为 `pocket` 对象；`search_actives` 也不会把它们当成分层依据。

### 3.2 模型先验调用

工具输入只有 `target`（UniProt 编号）。模型调用走 `core/local_llm.complete_json()`，使用 OpenAI 兼容端点，返回一个 JSON 对象。地址、模型名与密钥都取 `connection.toml`，与 agent 共用同一份连接配置；没有连接配置时退回 `VSA_LOCAL_LLM_URL` 与 `VSA_LOCAL_LLM_MODEL`。`local_llm` 默认超时 30 秒、不重试；这个工具因为要列全部口袋，单次给 60 秒。共用 OpenCode 网关时自动带 `x-opencode-session`，并下发 `reasoning_effort: none`；该网关的推理模型默认先想再答，完整口袋先验常在 20～40 秒。

模型端点不可用或返回内容无法解析时，工具返回 `ToolResult(failed=True)`，写明端点与模型；这条路径没有数据库或结构替代答案。

提示词要求模型对每个候选做空间检查：必须有可辨认的腔壁，能明确容纳小分子、肽段或抗体 CDR，才算封闭或半封闭腔；包括正构位点、变构位点、孔道内腔、融合肽或茎部口袋。平坦或浅表表位、螺旋间凹槽、亚基界面、膜界面、胞内螺旋表面、门控残基带与铰链不算口袋，最多并进主要口袋的关键残基、特点或其他信息。同一腔体只列一次，孔道与门控区合成一条；没有合格腔体时 `pockets` 为空。每个口袋给出：

- `name`：口袋名；
- `structural_basis`：PDB 编号、共晶配体、文献或突变实验；
- `group_preference`：适用组别、亚型或物种；
- `key_residues`：一字母氨基酸加序号；
- `overview`：几何、理化性质、功能与成药性；
- `other_information`：别名、位置、已知配体、突变影响、争议与覆盖度。

模型返回的形状：

```json
{
  "overview": "该靶点常见 ATP 位点与一个变构位点；ATP 位点证据最多。",
  "pockets": [
    {
      "name": "ATP",
      "confidence": "high",
      "structural_basis": "1M17（EGFR+erlotinib）、4HJO（EGFR+gefitinib）",
      "group_preference": "野生型与常见突变型",
      "key_residues": ["L718", "T790", "M793"],
      "overview": "位于铰链区，已有大量抑制剂。",
      "other_information": "别名：ATP 位点；已知配体：erlotinib、gefitinib。"
    }
  ]
}
```

工具对模型输出再做一次校验：

- `confidence` 只能是 `high`、`medium`、`low`。
- 关键残基只接受 `^[A-Z][0-9]+[A-Z]?$` 的形式；不合法时整条结果失败，不做猜测修正。
- `pockets` 最多 24 条，关键残基每个口袋最多 20 个；总说明最多 4000 字，单口袋 `overview` 最多 800 字，`structural_basis` 最多 400 字，`group_preference` 最多 160 字，`other_information` 最多 800 字。
- 不认识的字段直接拒绝，避免模型把额外内容塞进结果。

模型先验不做缓存。同一个靶点重复调用会重新问模型，避免把一次幻觉固化成长期记录。`pocket_intel` artifact 的目录键包含模型名与提示词版本，便于追查。

### 3.3 产物

```json
{
  "schema_version": 2,
  "target": {"uniprot": "P00533"},
  "prior": {
    "model": "local",
    "prompt_version": "pocket-prior-1",
    "overview": "",
    "pockets": []
  }
}
```

### 3.4 返回与登记

`search_pocket_information` 返回：

- 一段口袋总览；
- 一张五列表格：位点、结构依据、组别偏好、关键残基与特点、其他信息；
- `pocket_intel` artifact handle 与路径。

登记规则：

- `pocket_intel` artifact 登记为 `artifact`，`meta.kind="pocket_intel"`，`meta.source="prior"`。
- 所有口袋都留在 artifact 的 `prior` 段；本工具不登记 `pocket` 对象。
- 要选定正式口袋，交给 `pocket` 角色用结构计算与用户确认。

## 4 结构化交付

### 4.1 两层结构

- **Agent 间**：`AgentReport` 已经是结构化合同，字段包括 `findings`、`conclusions`、`evidence`、`artifact_refs`、`limitations`、`unresolved_questions`。
- **正式交付物**：`submit_dossier` 提交一份 JSON，校验通过后原子写入磁盘并登记 artifact；最终回答只写摘要与 handle。

`AgentReport` 的字段不改。它继续做信封；完整内容放在 dossier artifact 里，父会话按需读取。

### 4.2 `submit_dossier` 的 schema

```json
{
  "schema_version": 1,
  "question": "EGFR 的 ATP 口袋与已知活性配体",
  "pocket_overview": "该靶点有 ATP 位点与一个变构位点；ATP 位点有共晶结构支持。",
  "targets": [
    {
      "ref": "target:P00533",
      "name": "EGFR",
      "uniprot": "P00533",
      "ensembl": "ENSG00000146648",
      "pdb_ids": ["1M17", "4HJO"],
      "summary": "受体酪氨酸激酶，ATP 结合位点位于 N 叶与 C 叶之间。",
      "evidence_refs": ["uniprot:P00533", "pdb:1M17"]
    }
  ],
  "pockets": [
    {
      "ref": "pocket:target:P00533:ATP",
      "artifact_ref": "artifact#5",
      "target": "P00533",
      "name": "ATP",
      "location": "N 叶与 C 叶之间的铰链区",
      "key_residues": ["L718", "G719", "T790", "M793"],
      "ligand_types": ["ATP-competitive"],
      "pdb_ids": ["1M17", "4HJO"],
      "evidence_class": "experimental_structure",
      "confidence": "high",
      "evidence_refs": ["pdb:1M17", "pdbe:1M17"]
    }
  ],
  "prior_pockets": [
    {
      "artifact_ref": "artifact#5",
      "target": "P00533",
      "name": "变构位点",
      "location": "C 叶外侧",
      "key_residues": ["unknown"],
      "ligand_types": ["allosteric"],
      "confidence": "low",
      "rationale": "该家族存在变构抑制剂，但本靶点的具体位点未核对。",
      "caveats": "只有模型先验，没有结构或数据库位点证据。",
      "evidence_class": "inference",
      "evidence_refs": ["artifact#5"]
    }
  ],
  "ligands": [
    {
      "ref": "ligandset#3",
      "scope": "pocket",
      "pocket": "pocket:target:P00533:ATP",
      "count": 42,
      "activity_types": ["IC50", "Ki"],
      "evidence_class": "experimental_activity",
      "evidence_refs": ["chembl:P00533"]
    }
  ],
  "conclusions": ["EGFR 的 ATP 口袋有共晶结构支持，关键残基为 L718、T790、M793。"],
  "evidence_refs": ["uniprot:P00533", "pdb:1M17", "chembl:P00533"],
  "limitations": ["变构位点只有模型先验，未用结构核对。"],
  "unresolved_questions": ["T790M 突变下的口袋体积是否仍适合现有配体？"]
}
```

约束：

- `targets` 至少一条；`pocket_overview` 必填。
- `pockets[].ref` 必须指向工作区里已有的 pocket 对象；`pockets[].artifact_ref` 必须指向 `pocket_intel` artifact。
- `prior_pockets` 不要求 `ref`，`evidence_class` 只能是 `inference`，`artifact_ref` 必须指向 `pocket_intel` artifact。
- `ligands[].ref` 必须是登记表里的 ligandset；`scope=pocket` 时必须给证据支持的口袋对象，不接受只有先验的口袋。
- `evidence_class` 只能是 `experimental_activity`、`experimental_structure`、`database`、`literature`、`user_data`、`prediction`、`inference`。
- `confidence` 只能是 `high`、`medium`、`low`；`scope` 只能是 `target`、`pocket`。
- 字段缺失、handle 不存在、类别不认识时，返回 `ToolResult(failed=True, output=字段路径与可选值)`，不写文件、不登记 artifact。
- 数组按条数与文本长度设预算，超出时截断并写明还剩多少。

### 4.3 写入与登记

成功时：

1. 用 `domain/products.py` 的 `content_dir()` 建内容寻址目录，写入 `dossier.json`，最后写 `params.json` 作为提交标记。
2. 用 `state/ledger.py` 的 `ledger.add("artifact", ...)` 登记，`meta.kind="research_dossier"`。
3. 在同一份 artifact 上挂 target、pocket、ligandset 与 evidence 的引用。
4. 返回 `artifact#N`、绝对路径、目标、证据口袋、先验口袋、配体条数与一段摘要。
5. 更新或登记一份 `report` 科研对象，`refs` 指向 dossier artifact；单靶点时身份键用 UniProt 登录号，多靶点时用任务号。

### 4.4 交付合同

`ResearchDossier` 从 `manual` 改成 `handle`：

```python
"ResearchDossier": Contract(
    "ResearchDossier",
    "handle",
    "artifact",
    "结构化调研档案",
    meta_kind="research_dossier",
)
```

`validators/delivery.py` 于是能机械检查这份交付物；`unverifiable()` 不再把 `ResearchDossier` 列为「没验」。

`REPORT_REQUIREMENTS["research"]` 改为：

```python
("evidence_refs", "artifact_refs", "limitations", "unresolved_questions")
```

最终回答写成：

```text
结论：……
产物：artifact#7（结构化调研档案）
证据：uniprot:P00533、pdb:1M17、chembl:P00533
局限：变构位点只有模型先验，未用结构核对。
未决：T790M 突变下的口袋体积是否仍适合现有配体？
```

### 4.5 为什么不把整条最终消息写成纯 JSON

- `OpenAICompatProvider.stream()` 的请求体没有 `response_format`（`provider.py:391-404`），API 层不保证只出 JSON。
- `execution/reports.py` 仍按行抽取最终正文；纯 JSON 需要另写解析与失败分支，模型少一个括号就会让整份报告不合格。
- 界面会直接显示原始 JSON，用户读不了；结构化档案作为 artifact 已经足够机器使用。

如果确实要纯 JSON，最低改动是：最终消息只写一个 fenced JSON 块，`execution/reports.py` 用 `search_reasoning/jsonio.parse_json` 解析，再用同一份 dossier 校验器验字段；解析失败时把报告标成 `partial` 并写明字段路径。这条路径可行，可靠性低于工具提交。

## 5 执行流程

```mermaid
flowchart TD
  Q[蛋白名 / UniProt / PDB] --> T[target_lookup 解析身份]
  T --> P[target_profile 靶点档案]
  T --> S[search_pocket_information 口袋情报]
  S --> R[数据库与文献位点]
  S --> M[模型先验口袋总览]
  R --> A[pocket_intel artifact]
  M --> A
  A --> L[search_actives 蛋白或口袋层级活性配体]
  L --> C[fetch_compound 单化合物补充]
  P --> D[submit_dossier]
  A --> D
  C --> D
  D --> E[ResearchDossier artifact]
  E --> F[AgentReport 摘要与引用]
```

流程说明：

1. `target_lookup` 解析名称、UniProt 或 PDB，登记 target 对象与 target artifact。
2. `target_profile` 按需取疾病、可成药性、临床与安全性；疾病到靶点的反查也走这一件。
3. `search_pocket_information` 只问模型先验，生成口袋总览与五列表格；所有条目标 `inference`，不登记正式口袋。
4. `search_actives` 取蛋白层级或证据支持的口袋层级活性配体集；`fetch_compound` 补单化合物结构。
5. `literature`、`corpus`、`web` 补文献、本地语料与网页证据；`add_evidence` 给证据定级。
6. `submit_dossier` 汇总三类情报，写入 JSON 并登记 artifact。
7. 最终回答给结论、artifact handle、证据、局限与未决问题。

## 6 写入归属

| 内容 | 归属角色 | 说明 |
| --- | --- | --- |
| target 对象、target artifact | `research` | 身份键用 UniProt 登录号 |
| `pocket_intel` artifact | `research` | 只含模型先验，`meta.source="prior"` |
| 模型先验口袋 | `research` | 只进 `pocket_intel` artifact 的 `prior` 段，不登记为 pocket 对象 |
| 已知活性 ligandset | `research` | 蛋白层级或证据支持的口袋层级 |
| `research_dossier` artifact、`report` 对象 | `research` | 正式交付物 |
| 结构条目、计算得到的口袋、当前受体 | `pocket` | 身份键用 `receptor#N:pM` |
| 扩展配体集、SAR 配体集、类似物 | `ligand` | 与已知活性集分开登记 |

## 7 验收

1. `python tools/check_agents.py --verbose`：research 12 件工具，token 开销不超过角色上限；`pocket_intel` 与 `submit_dossier` 在名单里，且没有出现两次。
2. `python tests/test_agent.py --only tools`：合并后的工具参数与动作分支有断言；模型先验不可用时返回失败，不返回没有先验的替代答案。
3. `python tests/test_smoke.py`：完整流程能产出 target 对象、`pocket_intel` artifact、ligandset 与 `ResearchDossier` artifact。
4. 交付验收：`ResearchDossier` 按 `artifact` 与 `meta.kind=research_dossier` 判定；缺少 artifact 时报告不合格。
5. 证据分级：`prior_pockets` 的 `evidence_class` 只能是 `inference`；模型给出的结构依据不能升级为 `experimental_structure`。
6. 唯一来源：`pocket_intel` artifact 不含 `retrieved` 或 `conflicts`，模型不可用时直接失败。
7. 预算：口袋总览不超过 4000 字，先验口袋不超过 24 条，关键残基每个口袋不超过 20 个，单口袋特点不超过 800 字。

## 8 实施顺序

1. 改 `roles/agents.toml`、`roles/catalog.py`、`roles/templates.py`、`dist/rules/agents/research.md` 与 `dist/AGENTS.md`，先写定 12 件名单、角色边界与写入归属。
2. 合并 `domain/opentargets.py`、`domain/chembl.py`、`domain/literature.py`、`domain/corpus.py`、`domain/websearch.py`。
3. 扩展 `domain/pocket_intel.py`：实现模型先验调用、校验、五列表格与 `pocket_intel` artifact。
4. 新增 `research/dossier.py` 与 `domain/dossier.py`：实现 schema、校验与 `submit_dossier`。
5. 改 `validators/output_contract.py` 的 `ResearchDossier` 合同，改 `roles/catalog.py` 的报告要求。
6. 更新 `domain/all_tools.py`、`domain/__init__.py`、`debug_tools.py`、`tests/test_agent.py`、`tools/check_agents.py`。
7. 跑 `python tools/gen_tools_doc.py`、`python tools/check_all.py`、`python tests/test_smoke.py`、`python tools/check_agents.py --verbose`。
8. 重建 `dist/VSAgent`；旧 exe 里没有合并后的工具、模型先验调用与 `submit_dossier`。

## 9 未定事项

- 本地模型端点是否在打包产物里默认可用；不可用时口袋情报直接失败，没有数据库替代路径。
- 模型先验是否需要单独保存模型名、提示词版本与生成时间；当前方案写进 `pocket_intel` artifact 的 `prior` 段。
- 多靶点 dossier 的 `report` 对象身份键用任务号还是每个靶点各一份；当前方案按单靶点 UniProt、多靶点任务号处理。
- 结构获取与口袋计算仍由 `pocket` 做；research 只给候选与证据，不在这一层选正式口袋。
