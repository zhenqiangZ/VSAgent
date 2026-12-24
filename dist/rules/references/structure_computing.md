# Python 计算参考

先查看本次输入清单、解释器和已经验证的依赖。已有证据足够时直接回答。需要计算时，根据用户指定的方法、数据格式和交付要求选择可靠工具。

优先直接使用成熟库。只有需要统一编号、单位、来源或交接格式时，再选择已公布的项目适配接口。按需要查阅单个接口签名和返回值。不要把程序源码目录或历史测试文件作为参考资料。

对一批输入，尽量由同一程序完成校验、逐项处理、异常收集和汇总。对无法处理的项记录原因，区分未提供、未测量、处理失败与真实零值。不要把整份原始数据和调试流水打印到对话中。

先验证覆盖范围、对象身份、单位、定义及异常，再解释结果。用户指定的软件不可用时说明限制。不要擅自更换方法、安装依赖或联网下载。

脚本和中间数据写入工作目录。完整交付文件放入输出目录。复核需要时保留输入版本、关键参数、脚本和结果的对应关系。正式登记通过获准接口完成。

## 已核验接口与版本（由构建清单生成）

本附录只列本次独立安装与测试通过的库、接口和版本；未核验的候选不在可调用能力清单中。坐标与距离单位为埃（Å）；同一性、覆盖度等比例为 0–1 无量纲值。

适配包 `vsagent-science` 版本 `0.1.0`；独立安装验证解释器 Python 3.12.6；项目锁定运行时 Python 3.12.11（linux-x86_64）。

### 已验证的库

- `gemmi` 0.7.5（`gemmi`，实际导入通过）
- `numpy` 1.26.4（`numpy`，实际导入通过）
- `scipy` 1.14.1（`scipy.spatial.cKDTree`，实际导入通过）

### 可调用接口

- `read_structure(source: str | Path, *, format: str | None = None, label: str = '') -> StructureRecord`
  - 约定：读取 PDB/mmCIF；保留模型、链、作者编号、label_seq、插入码、替代位置、元素和来源；缺坐标记 None，不补零
- `get_residues(document, *, model=1, chain=None, entity_type=None) -> tuple[ResidueRecord, ...]`
  - 约定：按模型、链与实体类别筛选，保持源文件顺序
- `select_atoms(document, *, model=1, chain=None, residues=None, atom_name=None, polymer=None, hetero=None, altloc=None) -> tuple[AtomRecord, ...]`
  - 约定：返回值顺序与对象索引一致；不合并重复对象
- `get_coordinates(atoms) -> numpy.ndarray  # (N, 3) float64, Angstrom`
  - 约定：缺坐标抛 MissingCoordinateError，不自动补为零
- `get_sequences(document, *, model=1) -> dict[str, str]`
  - 约定：第一条模型上聚合物链的一字母序列，保持链顺序
- `get_missing_residues(document, *, model=1) -> dict[str, dict]`
  - 约定：声明与观测分列；无声明时 missing=None/status=unknown，不把未知写为 0
- `get_ligands(document, *, model=1) -> tuple[ResidueRecord, ...]`
  - 约定：非聚合物非水残基；未知实体类别保留
- `neighbor_indices(points, queries, cutoff, *, inclusive=True) -> list[numpy.ndarray]`
  - 约定：SciPy cKDTree 邻域；单位埃；默认 <= 边界，可切换 <；重复点按索引保留
- `minimum_distances(points, queries, *, max_distance=None) -> numpy.ndarray  # (M,) Angstrom`
  - 约定：空参考点集未定义并抛错；max_distance 外返回 inf 与 0 区分
- `kabsch(moving, fixed) -> RigidFit(rotation, translation, rmsd)`
  - 约定：moving 到 fixed；行数组 X' = X @ R.T + t；真旋转；退化或非法输入抛错
- `apply_transform(rotation, translation, points) -> numpy.ndarray`
  - 约定：单位埃；不修改输入；空数组返回 (0, 3)
- `identity(left, right) -> tuple[float, float]`
  - 约定：同一性分母为较短序列；同时给出覆盖度；空序列 (0.0, 0.0)
- `best_pair(receptor, candidate) -> tuple[str, str, float, float] | None`
  - 约定：按 (同一性, 覆盖度) 选链对；方向为受体侧 → 候选侧
- `residue_correspondence(fixed_keys, moving_keys) -> list[tuple[key, key]]`
  - 约定：fixed → moving 配对；键含链、作者编号、插入码、残基名并保留原键对象
- `same_protein(identity_value, coverage, *, floor, coverage_floor) -> bool`
  - 约定：两道阈值由调用方显式给出，通用层不暗定项目门槛
