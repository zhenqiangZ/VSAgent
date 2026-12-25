# RT5 并行合成夹具（v1.0.0）

本目录是 RT5 Wave 0（P00）冻结的只读共享合成夹具，供 S01 至 S07 并行开发、
P10 集成接线和 S08 独立验收使用。**所有内容均为合成数据，不含真实用户会话、
真实结构文件、密钥或真实业务数据；不得注入产品提示词或生产规则。**

- 契约版本：`rt5-parallel-contracts/1.0.0`（见 `docs/autonomy/RT5-PARALLEL-CONTRACTS.md`）
- 夹具版本：`rt5-parallel-fixtures/1.0.0`
- 并行期间只读：任何改动必须回到 P00 记录原因、影响阶段并升版本；各并行包不得修改本目录。
- 完整性校验：`MANIFEST.json` 记录每个文件的大小与 sha256；可用
  `.venv/bin/python -c "import json,hashlib,pathlib; ..."` 或 `sha256sum -c` 派生清单核对。
- 字符口径：`02_output_boundary` 中的 `chars` 指 Unicode 码点数（Python `len(str)`）；
  这些文件为 ASCII，字节数等于字符数，`boundary_manifest.json` 同时记录两者。

## 夹具清单

| 组 | 路径 | 覆盖 | 主要消费者 |
|---|---|---|---|
| 1 混合输入 | `01_mixed_input/` | 普通文件、普通目录、报告目录（入口/附表）、未授权同级文件与目录内未列成员、单文件对照；C1 形状 `input_declaration.json` | S01、S02、S05、S08 |
| 2 输出边界 | `02_output_boundary/` | JSON/CSV/表格/错误日志/普通文本 × 3,999、4,000、4,001 字符与 12,000 字符超预算；含尾标记与解析校验 | S03、S04、S05、S08 |
| 3 A/B/C/D 错配 | `03_abcd_mismatch/` | A=null、B=5.56、C=3.35、D=3.13；重排行、重复显示名、版本替换、长表尾行冲突标记；错误/正确报告样例 | S05、S06、S08 |
| 4 五轮回放 | `04_five_round_replay/` | 五轮原文（仅离线回放）、A 缺失、B≠C、D=0、长表尾行冲突、v1→v2 仅修改 B | S08、P10、S05 |
| 5 权限替身 | `05_permission_stubs/` | `permission.ask`/`permission.displayed`/用户选择 once/task/deny/grant 命中与撤销事件脚本及替身 | S01、S08 |
| 6 环境故障 | `06_environment_faults/` | 后端不可用、只读被破坏、目录成员变更、过期引用、无权读取、必交文件不存在 | S01、S02、S03、S05、S08 |
| 7 角色×模式 | `07_role_modes/` | 主会话、任务子角色、维护模式、无工具角色 × 中文/英文规则与快照 | S02、S06、S08 |
| 契约桩 | `rt5_contract_stubs.py` | C1–C8 类型/协议/空实现（只读共享输入，不含生产逻辑） | S01–S07、P10、S08 |

## 各组说明

### 01_mixed_input
- `plain_input.txt`（普通文件）、`plain_dir/notes.txt`（普通目录）、
  `report_dir/`（报告目录：`report.md` 入口、`appendix.csv` 附表、
  `report_manifest.json` 声明 `members=["appendix.csv","report.md"]`）。
- 未授权文件：`unlisted_sibling.txt`（报告目录同级）与
  `report_dir/unlisted_notes.txt`（目录内未列成员），均不得暴露。
- `single_file_control.txt` 为单文件对照组。
- `input_declaration.json` 提供 C1 字段形状的声明（ref/kind/purpose/access/
  members/entrypoint/version/readonly/state/reason/impact）。

### 02_output_boundary
- 每个格式四份：`*_3999.*`、`*_4000.*`、`*_4001.*`、`*_over.*`（均为合法的完整原始输出）。
- 所有文件包含可定位尾标记 `TAIL_<FORMAT>_<BOUNDARY>`；CSV 含引号内换行；
  JSON 可被 `json.loads` 解析；Markdown 表格列数一致；错误日志含异常类型与栈帧。
- `boundary_manifest.json` 记录目标/实际字符数、字节数、行数、尾标记、解析校验与 sha256。
- 夹具只描述“原始输出”，不规定投影/裁剪算法；投影规则见契约 C3。

### 03_abcd_mismatch
- `results_v1.json`：稳定对象键 `obj_A`–`obj_D`，A 为 null 且 `missing_kind="unknown"`，
  B=5.56、C=3.35、D=3.13；B 与 C 共用显示名 `Synthetic Shared Site`（检验不得按显示名/数组位置绑定）。
- `results_v1_reordered.json`：同内容重排（C/A/D/B）。
- `results_v2.json`：版本替换（B 5.56→5.62，`supersedes: v1`）。
- `long_table.csv`：40 行；末行 `row_040` 的 `conflict_marker=TAIL_CONFLICT_ROW`，
  把 obj_B 写成 3.35（与 B=5.56 冲突）。
- `report_bad_v1.md` 复现“把 C 的 3.35 写到 B 上”，必须被一致性检查拒绝；
  `report_good_v1.md` 为正确绑定样例。
- `fixture_manifest.json` 汇总预期值、缺失类型与检测要求。

### 04_five_round_replay
- `round_prompts.json`：S08 五轮原文，仅限离线回放，**严禁注入产品**。
- `inputs_v1/` 与 `inputs_v2/`：v2 与 v1 仅 `second_input.json` 不同
  （`input_version` v1→v2；`obj_B.value` 5.56→5.90），其余文件逐字节相同。
- v1/v2 数据：A 缺失（null，`missing_kind="untested"`）、B/C 数值不同（5.56/3.35）、
  D=0（`missing_kind="zero"`，真实零）；长表最后一行 `row_030` 带 `TAIL_CONFLICT_ROW`。
- `expected_rounds.json`：逐轮预期检查点（文字说明、B/C 比较、尾行冲突、D/A/C/B 顺序、第五轮新旧差异与授权范围）。

### 05_permission_stubs
- `permission_events.json`：四组合成事件脚本（任务授权三次同范围、仅本次不覆盖后续、
  拒绝不产生授权、撤销后失效）。
- `permission_trace_expected.json`：逐场景期望计数（ask/displayed/choice/grant hit/allowed/denied）。
- `permission_double.py`：只记录事件的选择替身（**非生产代码**，不导入 VSAgent）。

### 06_environment_faults
- `scenarios.json`：六类故障场景的前提与语义预期。
- `report_dir_v1/` 与 `report_dir_v2/`：成员变更样例（v2 中 `appendix.csv` 缺失、`report.md` 内容变化）。
- `expired_reference.json`：过期 C3 引用样例（`expiry=2000-01-01T00:00:00Z`）。
- `unauthorized_secret.txt`、`readonly_broken/input.txt`、`outputs_missing_required/placeholder.txt`
  为对应场景文件。

### 07_role_modes
- `role_mode_matrix.json`：4 模式 × 中英文 = 8 条预期矩阵，含必须不出现的旧共享文案。
- `snapshots_zh.md` / `snapshots_en.md`：合成期望快照（不含旧共享文案与未替换占位符）。

## 使用约束
1. 夹具为只读共享输入；并行包不得复制后改写夹具来让自己的实现通过。
2. 测试断言应核验语义（对象键、单位、缺失类型、授权边界、可恢复性），不要只比较字符串。
3. 任何阶段若发现夹具缺口，在回执中记录并交 P10/P00 评估版本变更，不自行修改本目录。
