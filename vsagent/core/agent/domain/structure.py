"""实验结构（PDB 条目）的取回与导入。

虚拟筛选的第一个具体动作是「拿一套坐标」。UniProt 回答了**这是什么蛋白**、
ChEMBL 回答了**已知答案是什么**，但对接要的是一套**具体的实验结构**——同一个蛋白
可以有几十套，分辨率、覆盖的序列段、带什么配体、什么构象各不相同，选哪一套直接决定
后面所有结果。

`load_structure(source=pdb)` 做这件事：编号 → 写盘的坐标文件 + 这份「这套结构里有什么」的摘要
（方法、分辨率、每条链的残基范围与缺口、配体、水、交替构象），并登记成会话登记表里的
一个 `receptor` 条目（状态是**原始结构**，还没准备）。

四条口径值得单独说明：

**只认 PDB 编号，不认 UniProt 编号。** 一个 UniProt 编号对应多套结构，选哪套是一个
决定，工具不该替用户做。方向是单向的：`target_lookup` 的返回值里带着可用结构清单
（含分辨率与链覆盖范围），从那里挑一个编号喂进来。

**元数据全部从坐标文件里就地解析，不额外查接口。** 标题 / 分类 / 沉积日期 / 方法 /
分辨率在 HEADER、TITLE、EXPDTA、REMARK 2 里；链与残基范围在 SEQRES 与 ATOM 里；
配体、修饰残基、水在 HETATM 与 MODRES 里。好处不只是省一次请求：**读盘路径与首次
下载路径会走同一段解析**，所以缓存命中也拿得到完整信息，不需要给坐标文件配一份
sidecar 元数据。这些解析都用不上化学依赖——固定列文本而已，所以这个工具在没装
化学依赖的机器上照样能用。

**超大条目：装了 gemmi 就现场转成 PDB，没装才是两档错误。** RCSB 对超出 PDB 格式
上限的条目不提供 `.pdb`，只给 mmCIF（实测 4YBB 29.5 万原子、3J3Q 244 万原子：`.pdb`
404 而 `.cif` 200）。下游读不了 mmCIF，所以这条路只有两种诚实做法：能转就转成 PDB
再登记（`source_format=mmCIF` 记在正文的一行 REMARK 与 meta 里），不能转就当场说清
「这个条目取不了、为什么」——取回一份用不了的文件、还把它登记成受体，会在几步之后
以另一种面目炸开。所以没装 gemmi 时仍是两档错误：两个格式都没有 = 编号不存在；
只有 mmCIF = 结构太大，建议换一个覆盖同一蛋白的小结构。

**NMR 结构有多套模型，统计只算第一套。** 不做这一步的话，1D3Z 的 10 套模型会让原子数
变成 10 倍，而「观测到的残基」这类按 (序号, 插入码) 去重的统计又不受影响——两个数
一错一对，比都错更难发现。摘要里会写明模型套数。

最后一条只关于两个导入动作：**只有 `load_structure(source=file)` 与 `import_ligandset` 收路径，
而且它们都会把输入落盘一份。** 其余工具一律收 handle；但自备结构（同源建模、突变体、
冷冻电镜局部重建）与自备配体库是真实需求，模型也确实编得出 `D:/work/model.pdb`。
折中是把「收路径」压缩成这两个动作：导入时**复制进产物目录**，登记成 receptor / ligandset，
之后它和远端取回的条目完全一样（handle 在手，路径不再出现在任何签名里）。

复制而不是原地引用，理由是**登记表必须拥有自己的输入**：用户那个文件可能在临时目录、
在网盘挂载点、或者下一分钟就被覆盖——那时指纹会变、条目变 `stale`，而准备受体是按
指纹缓存的下游动作，整条链会以一种看不出病因的方式重新跑一遍。顺带还让「远端取的」与
「本地导的」写进同一个目录，用户在磁盘上找东西只需要看一个地方。

**预测模型是另一条来源，但登记成同一种东西。** `load_structure(source=alphafold)` 按 UniProt 编号取
AlphaFold DB 的单体预测，解析、写盘、登记与 `load_structure(source=pdb)` 完全一样（都是 `receptor`、
都是 `stage="raw"`），差别只在摘要里必须把「这是猜的」说到位：没有密度图、没有配体、
没有分辨率，侧链取向与柔性区都是模型算出来的。它同时把 **pLDDT 逐残基**算出来
（AF 的 PDB 把 pLDDT 写在 B 因子列）——那是下游唯一能拿到的质量信号，不报出来，
模型就会把一段 pLDDT 30 的 loop 当成真实构象去解释结合。

**本地导入只收 PDB 坐标（`.pdb` / `.ent`），mmCIF 明确拒绝。** 远端那条路能转，
是因为 RCSB 的 mmCIF 是我们自己下的、格式可信；用户手里的 `.cif` 可能是任何变体，
静默转换失败比当场拒绝更糟。拒绝时必须给出可走的路（先转格式，或换一个小一些的
等价条目），否则用户只会觉得「不支持」。
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from vsagent.core.agent.state.ledger import SessionLedger, fingerprint_bytes, fingerprint_text
from ..tools import DependencyError, Tool, ToolError, ToolResult, ToolSpec
from ...file_log import record as log_read
from . import http, uniprot
from .pdbtext import (
    ATOM_ALT_LOC,
    ATOM_CHAIN,
    ATOM_INSERTION_CODE,
    ATOM_NAME,
    ATOM_RESIDUE_NAME,
    ATOM_RESIDUE_NUMBER,
    WATER_RESIDUES,
)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
BASE_URL = "https://files.rcsb.org/download"
ALPHAFOLD_API = "https://alphafold.ebi.ac.uk/api/prediction"
ALPHAFOLD_ENTRY_URL = "https://alphafold.ebi.ac.uk/entry/{entry_id}"
"""AlphaFold DB 的两个地址：一个按 UniProt 编号列出模型，一个是给人看的条目页。"""

AF_ENTRY_PATTERN = re.compile(r"^AF-(.+)-F\d+$")
"""`AF-P00533-F1` 这种模型编号。用户（与模型）会把它当成「编号」直接交上来，
所以这里顺手接受，剥掉前后缀再走 UniProt 校验。"""

RCSB_ENTRY_URL = "https://www.rcsb.org/structure/{pdb_id}"
"""给人看的条目页。本地导入没有这一项，所以它由调用方显式传入，不进 meta 的默认值。"""

DOWNLOAD_TIMEOUT = 90.0

PDB_ID_PATTERN = re.compile(r"^[0-9][A-Za-z0-9]{3}$")
"""PDB 条目编号：四位，首位是数字（1M17、6VXX、4HHB）。"""

PDB_SUFFIXES = frozenset({".pdb", ".ent"})
"""本地导入能收的扩展名。`.ent` 是 PDB 格式的另一个常见后缀（AlphaFold 输出用它）。"""

MMCIF_SUFFIXES = frozenset({".cif", ".mmcif"})
"""认得出、但**故意不收**的扩展名。

单独列出来是为了给一条「你知道这是什么、为什么不收」的错，而不是混进「不认识的格式」。
mmCIF 是超大结构的唯一形态（见模块开头），下游读不了它。"""

MAX_IMPORT_BYTES = 64 * 1024 * 1024
"""本地导入的体积上限（64 MB，PDB 文本格式顶格的十倍左右）。

不是性能考虑，是**误报的拦截网**：PDB 格式的原子数上限是 10 万，对应文本约 8 MB。
一个远超它的「.pdb」多半是别的什么东西（二进制、打包文件、整个数据库导出）被改了后缀。
让这种文件进来，解析会安静地只读到开头一小部分原子，然后登记成一个「有链、但少了一大截」
的受体——那比直接拒绝危险得多。"""

MAX_LIGANDS_IN_DIGEST = 6
"""摘要里最多列几种配体。

列全没有意义——一套带糖基化的结构能凑出十几种杂原子，而摘要的用途是「让人扫一眼判断
这套结构值不值得用」。完整清单在条目 meta 里（它随登记表存档写盘）。"""

MAX_CHAINS_IN_DIGEST = 12
MAX_HETERO_CHAINS_IN_DIGEST = 3
"""摘要里最多列几条链。

**两种链的上限差这么多，因为对下一步的意义完全不同**：聚合物链是准备受体的必选参数，
每条都要看见；而非聚合物链（糖链、离子、游离配体）动辄十几条——实测 6VXX 有 15 条糖链，
逐条列出来会把真正要看的 A/B/C 三聚体挤到视野之外。上限生效时摘要里会说明略去了几条。"""

UNSAFE_STEM = re.compile(r"[^0-9A-Za-z._-]+")
"""导入时文件名里允许留下的字符。

写盘的这份文件会进路径、进 meta、还会被渲染到终端上，所以名字过一遍白名单比事后转义
省事。卷进来的字符通常是空格、中文、括号、引号——用户从邮件或网盘里存下来的文件很常见。"""


def structure_dir() -> Path:
    """结构文件的存放处，与状态文件、靶点缓存同处一个家目录。"""
    return Path.home() / ".vsagent" / "structures"


# ---------------------------------------------------------------------------
# 列位
#
# PDB 是**固定列**格式，列位算错不会报错、只会静默读出一段不对的东西，
# 所以每一个切片都单独成常量并标出规范里的列号（列号 1-based，切片 0-based）。
# 原子行的列位在 pdbtext.py 里已经定义过，这里只补本模块独有的那几段——
# 两处各写一份的话，「链分类」与「链选择」迟早对不上。
# ---------------------------------------------------------------------------
HEADER_CLASSIFICATION = slice(10, 50)
HEADER_DEPOSITION_DATE = slice(50, 59)
HEADER_ID_CODE = slice(62, 66)
"""`HEADER` 里的条目编号列（规范里的 63–66 列）。

**实测核对过**：1M17 / 1ATP / 4HHB / 1D3Z / 6VXX / 7ZSH / 2HHB 七套真实记录的这一列
都是各自的编号、且总长 80。本地导入时靠它认回「这份文件其实是哪个条目」——
从 RCSB 官网手下的文件都带着它。"""

WRAPPED_TEXT = slice(10, 80)
"""`TITLE` / `EXPDTA` 的正文列（规范里的 11–80 列）。

**不能用 `line[6:]`**：这两类记录的续行在 **9–10 列放序号**
（`TITLE    2 ANILINOQUINAZOLINE …`），从第 6 列起切会把它一起读进正文，
拼出来的标题就是「…DOMAIN WITH 4- 2 ANILINOQUINAZOLINE…」。"""

SEQRES_CHAIN = 11
SEQRES_LENGTH = slice(13, 17)
MODRES_RESIDUE_NAME = slice(12, 15)

ATOM_B_FACTOR = slice(60, 66)
"""原子行的 B 因子列（规范里的 61–66 列）。

实验结构里它是温度因子，**AlphaFold 的 PDB 把它当 pLDDT 用**（每个原子都写同一个
按残基算出来的值）。同一个列位装两种含义，所以只能由调用方决定怎么解释——
`parse_pdb` 不读它，`_plddt_facts` 只对预测模型读。"""

RESOLUTION_PATTERN = re.compile(r"RESOLUTION\.\s+([0-9.]+)\s+ANGSTROM")


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ChainFacts:
    """一条链在**第一套模型**里的事实。"""

    chain_id: str
    is_polymer: bool
    """`SEQRES` 里出现过（或整份文件都没有 SEQRES 时的 ATOM 链）= 聚合物链。

    只有 `HETATM` 的链是糖链、孤立配体或离子——它们不代表一段可对接的肽链，
    但列出来有用：糖基化位点常常就在口袋边上。
    """

    seqres_length: int | None
    """`SEQRES` 里声明的残基数。None = 没有声明（这份文件没写 SEQRES）。"""

    observed_residues: int
    """`ATOM` 里实际出现的残基数（按 (序号, 插入码) 去重）。"""

    atom_count: int
    first_residue: int | None
    last_residue: int | None

    @property
    def missing(self) -> int | None:
        """声明了但没观测到的残基数——解析不清或无序区段的直接证据。

        None 表示无从比较。**注意它可能为 0**：「声明 249、观测 249」是最好的一种情况，
        跟「无从比较」完全不同，所以这里不用 0 兼任两种含义。
        """
        if self.seqres_length is None:
            return None
        return max(0, self.seqres_length - self.observed_residues)


@dataclass(frozen=True)
class StructureFacts:
    """一套坐标文件里解析出来的全部事实。"""

    pdb_id: str
    title: str
    classification: str
    deposition_date: str
    method: str
    resolution: float | None
    models: int
    chains: tuple[ChainFacts, ...]
    """聚合物链。"""

    hetero_chains: tuple[ChainFacts, ...]
    """只在 `HETATM` 里出现的链。"""

    ligands: tuple[tuple[str, int], ...]
    """非水、非修饰残基的杂原子残基 → 残基个数，按个数降序。"""

    modified: tuple[tuple[str, int], ...]
    """`MODRES` 里登记过的残基 → 个数。**它们属于聚合物**，不是该被删掉的配体。"""

    water_atoms: int
    total_atoms: int
    alt_locs: tuple[str, ...]

    @property
    def polymer_chains(self) -> tuple[str, ...]:
        return tuple(chain.chain_id for chain in self.chains)


def _join_wrapped(parts: list[str]) -> str:
    """把跨行的字段拼成一整句。

    **上一段以连字符结尾时不补空格**：化学名里的 `4-anilinoquinazoline` 会被 80 列
    宽度硬折成 `…WITH 4-` + `ANILINOQUINAZOLINE…`，补一个空格就成了 `4- ANILINO…`
    ——在化学人眼里像是拼错了。
    """
    out = ""
    for part in parts:
        if not part:
            continue
        if not out:
            out = part
        elif out.endswith("-"):
            out += part
        else:
            out += " " + part
    return out


def parse_pdb(text: str, *, pdb_id: str = "") -> StructureFacts:
    """把一份 PDB 坐标文件解析成事实。**单遍扫描**——最大的 `.pdb` 有十万行，
    每种记录各扫一遍就是五次全量遍历。

    **只读第一套模型。** NMR 结构动辄十套（实测 1D3Z 有 10 套），把十套的原子数加在
    一起会得到一个既不是「这套结构的规模」、也不是任何真实数字的东西；而按 (残基序号,
    插入码) 去重的统计又不受影响——两个数一错一对最难发现。

    `pdb_id` 留空时从 `HEADER` 的编号列认（本地导入走这条路）；显式给的值优先，
    免得一份内容被改过的文件把调用方说的编号顶上。
    """
    title_parts: list[str] = []
    method_parts: list[str] = []
    classification = ""
    deposition_date = ""
    header_id = ""
    resolution: float | None = None

    seqres_lengths: dict[str, int] = {}
    atom_counts: dict[str, int] = {}
    hetero_counts: dict[str, int] = {}
    residue_keys: dict[str, set[tuple[int, str]]] = {}
    residue_bounds: dict[str, list[int]] = {}
    hetero_residues: dict[str, int] = {}
    seen_hetero_residues: set[tuple[str, int, str]] = set()
    modified_names: set[str] = set()
    alt_locs: set[str] = set()

    models = 0
    water_atoms = 0
    total_atoms = 0
    in_first_model = True

    for line in text.splitlines():
        record = line[:6]

        if record == "ATOM  " or record == "HETATM":
            if not in_first_model:
                continue
            # 列位不够就先跳过：这一步只是**出摘要**，它对列位的要求比编辑那一层低。
            # 被截断的行在这里静默丢掉是刻意的——真正要拦的是后面 `pdbtext.parse`，
            # 它会就同一份文件给出一条「按标准列位读不出来」并指路的错。
            # 在这里抛的话，报出来的是 `IndexError`，而它离病因（列位不对）很远。
            if len(line) <= ATOM_ALT_LOC:
                continue
            chain = line[ATOM_CHAIN]
            residue_name = line[ATOM_RESIDUE_NAME].strip()
            if line[ATOM_ALT_LOC] != " ":
                alt_locs.add(line[ATOM_ALT_LOC])
            total_atoms += 1
            if record == "HETATM":
                hetero_counts[chain] = hetero_counts.get(chain, 0) + 1
                if residue_name in WATER_RESIDUES:
                    water_atoms += 1
                else:
                    try:
                        number = int(line[ATOM_RESIDUE_NUMBER])
                    except ValueError:
                        continue
                    key = (chain, number, line[ATOM_INSERTION_CODE])
                    if key not in seen_hetero_residues:
                        seen_hetero_residues.add(key)
                        hetero_residues[residue_name] = hetero_residues.get(residue_name, 0) + 1
                continue
            atom_counts[chain] = atom_counts.get(chain, 0) + 1
            try:
                number = int(line[ATOM_RESIDUE_NUMBER])
            except ValueError:
                continue
            residue_keys.setdefault(chain, set()).add((number, line[ATOM_INSERTION_CODE]))
            bounds = residue_bounds.setdefault(chain, [number, number])
            bounds[0] = min(bounds[0], number)
            bounds[1] = max(bounds[1], number)
            continue

        if record == "ENDMDL":
            in_first_model = False
        elif record == "MODEL ":
            models += 1
        elif record == "HEADER":
            classification = line[HEADER_CLASSIFICATION].strip()
            deposition_date = line[HEADER_DEPOSITION_DATE].strip()
            header_id = line[HEADER_ID_CODE].strip().upper()
        elif record == "TITLE ":
            title_parts.append(line[WRAPPED_TEXT].strip())
        elif record == "EXPDTA":
            method_parts.append(line[WRAPPED_TEXT].strip())
        elif record == "REMARK" and line.startswith("REMARK   2 RESOLUTION."):
            if resolution is None:
                resolution = _parse_resolution(line)
        elif record == "MODRES":
            modified_names.add(line[MODRES_RESIDUE_NAME].strip())
        elif record == "SEQRES":
            try:
                declared = int(line[SEQRES_LENGTH])
            except ValueError:
                continue
            seqres_lengths[line[SEQRES_CHAIN]] = declared

    def build(chain: str, *, is_polymer: bool) -> ChainFacts:
        bounds = residue_bounds.get(chain)
        return ChainFacts(
            chain_id=chain,
            is_polymer=is_polymer,
            seqres_length=seqres_lengths.get(chain) if is_polymer else None,
            observed_residues=len(residue_keys.get(chain, ())),
            atom_count=atom_counts.get(chain, 0) + hetero_counts.get(chain, 0),
            first_residue=bounds[0] if bounds else None,
            last_residue=bounds[1] if bounds else None,
        )

    # 没有 SEQRES 的文件（少见但合法）退回按 ATOM 认链：那些链确实是聚合物，
    # 不能因为文件没写 SEQRES 就把整份结构说成「没有肽链」。
    base_ids = sorted(seqres_lengths) if seqres_lengths else sorted(atom_counts)
    chains = tuple(build(chain, is_polymer=True) for chain in base_ids)
    hetero_only = sorted(set(hetero_counts) - set(base_ids))

    def ranked(names: set[str]) -> tuple[tuple[str, int], ...]:
        return tuple(
            sorted(
                ((name, count) for name, count in hetero_residues.items() if name in names),
                key=lambda item: (-item[1], item[0]),
            )
        )

    return StructureFacts(
        pdb_id=pdb_id or (header_id if PDB_ID_PATTERN.match(header_id) else ""),
        title=_join_wrapped(title_parts),
        classification=classification,
        deposition_date=deposition_date,
        method=_join_wrapped(method_parts),
        resolution=resolution,
        models=models or 1,
        chains=chains,
        hetero_chains=tuple(build(chain, is_polymer=False) for chain in hetero_only),
        ligands=ranked(set(hetero_residues) - modified_names),
        modified=ranked(modified_names),
        water_atoms=water_atoms,
        total_atoms=total_atoms,
        alt_locs=tuple(sorted(alt_locs)),
    )


def _parse_resolution(line: str) -> float | None:
    """`REMARK   2 RESOLUTION.    2.20 ANGSTROMS.` → 2.2

    NMR 结构的这一行写的是 `NOT APPLICABLE.`——那不是缺失数据，而是「分辨率这个
    概念对它不适用」，所以这里安静地返回 None 而不是报错。
    """
    match = RESOLUTION_PATTERN.search(line)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:  # pragma: no cover - 正则已限定为数字与点
        return None


def normalize_pdb_id(raw: str) -> str:
    """校验并规范化 PDB 编号。大小写不敏感，输出一律大写。"""
    text = str(raw).strip().upper()
    if not PDB_ID_PATTERN.match(text):
        raise ValueError(
            f"{raw!r} 不是 PDB 条目编号。编号是四位、首位为数字，例如 1M17、6VXX。"
            "UniProt 编号（P00533）与 AlphaFold 编号（AF-P00533-F1）都不是它——"
            "要取结构，先用 target_lookup 查这个靶点的可用结构清单，从里面挑一个编号"
        )
    return text


# ---------------------------------------------------------------------------
# 网络与写盘
# ---------------------------------------------------------------------------
def _structure_path(pdb_id: str) -> Path:
    return structure_dir() / f"{pdb_id}.pdb"


CIF_CONVERTED_PREFIX = "REMARK 999 本文件由 "
CIF_CONVERTED_MARKER = f"{CIF_CONVERTED_PREFIX}mmCIF 转换而来（原始坐标只有 mmCIF）"
"""转换过的文件在开头留一行 REMARK。

为什么不留一个 sidecar 文件：缓存只按 `<编号>.pdb` 一份文件存放，多了旁挂文件就有
「文件与旁挂不同步」的新状态。写在正文里，重新读盘时也认得出它从哪来——
`_source_format` 读的就是这一行。

**判定用前缀而不是整行**：这一行的措辞改过（早先写的是「由 RCSB mmCIF 转换」），
而按整行比对会让老缓存一夜之间变成「原生 PDB」——只影响一个 meta 字段，但那种错
刚好是没人会去看的那种。
"""


def _source_format(text: str) -> str:
    """这份坐标原本是什么格式。转换过的会有那行 REMARK。"""
    return "mmCIF" if text.startswith(CIF_CONVERTED_PREFIX) else "PDB"


def _cif_to_pdb(cif_text: str) -> str:
    """mmCIF → PDB 文本。

    **gemmi 只在函数体里导入**（纪律 8）：它装在可选的化学依赖里，顶层导入会让
    「没装化学栈」直接拖垮整个程序。缺依赖时抛 `ImportError`，由调用方翻成一条
    能照着做的错。
    """
    import gemmi

    document = gemmi.cif.read_string(cif_text)
    block = document.sole_block()
    structure = gemmi.make_structure_from_block(block)
    pdb_text = structure.make_pdb_string()
    if "ATOM" not in pdb_text and "HETATM" not in pdb_text:
        raise ValueError("转换出来的 PDB 里没有任何坐标记录")
    return f"{CIF_CONVERTED_MARKER}\n{pdb_text}"


def _download(pdb_id: str, *, timeout: float) -> tuple[str, str]:
    """取坐标文件，返回 `(PDB 文本, 原始格式)`。

    **错误分三档，因为三种 404 的成因完全不同。**

    `.pdb` 与 `.cif` 都没有 → 编号不存在，改参数才有用（不重试）。
    只有 `.cif` 且装了 gemmi → 现场转成 PDB，登记时记 `source_format=mmCIF`。
    只有 `.cif` 且没装 gemmi → 结构超出 PDB 格式上限，这个编号取不回来
    （不重试，但要说清原因、并给出可走的路）。

    网络那一层（超时、429、5xx）由 `http` 统一翻译成 `RetryableToolError`，
    404 由 `get_text_or_none` 变成 None，这里再按 `.cif` 是否存在分档；其余 4xx 原样抛出。
    """
    url = f"{BASE_URL}/{pdb_id}.pdb"
    text = http.get_text_or_none(url, {}, timeout=timeout, headers={"Accept": "text/plain"})

    if text is None:
        cif_text = http.get_text_or_none(
            f"{BASE_URL}/{pdb_id}.cif", {}, timeout=timeout, headers={"Accept": "text/plain"}
        )
        if cif_text is None:
            raise http.ToolError(
                f"RCSB 里没有编号为 {pdb_id} 的条目。请核对编号——"
                "它必须来自 target_lookup 返回的可用结构清单"
            )
        try:
            converted = _cif_to_pdb(cif_text)
        except ImportError:
            raise DependencyError(
                f"{pdb_id} 超出了 PDB 格式的上限（约 62 条链 / 10 万原子），RCSB 对这类"
                "条目只提供 mmCIF、不提供 .pdb，而受体准备读不了 mmCIF。可行的做法："
                "换一个覆盖同一蛋白、规模小一些的结构（用 target_lookup 看有没有别的"
                "条目），或者缩小范围（只取其中一个结构域）"
            ) from None
        except Exception as error:
            # 转换失败不写盘、不登记：半截 PDB 会被下次调用当成有效缓存读进来。
            raise http.ToolError(
                f"{pdb_id} 只有 mmCIF，转换成 PDB 失败（{type(error).__name__}：{error}）。"
                "换一个小一些的结构，或先用别的工具把它转成 PDB 再用 load_structure(source=file)"
            ) from None
        return converted, "mmCIF"

    if "ATOM  " not in text and "HETATM" not in text:
        # 200 而内容是别的东西（代理拦截页、配额提示页）。存下去只会变成一份
        # 「有文件、但读不出任何链」的假产物，不如当场失败。
        raise http.ToolError(
            f"RCSB 返回的内容不是坐标文件（HTTP 200、{len(text)} 字节，"
            f"开头是 {(text.strip()[:80] or '空')!r}）"
        )
    return text, "PDB"


def _write_structure(path: Path, data: str | bytes) -> None:
    """写盘坐标文件。

    先写 `.tmp` 再替换：中途写坏留下的是半截坐标文件，而下次调用会把它当成有效缓存
    读进来（解析出来少几条链、或者一条链都没有）。

    **用字节写入而不是 `write_text`**：后者默认把换行翻译成 `os.linesep`，于是同一份
    结构在 Windows 上写盘是 CRLF、Linux 上是 LF——内容相同、字节不同，内容指纹也就
    不同，跨平台的「这是同一份结构吗」判断失效。读写两侧都走字节，指纹才是内容的函数
    而不是平台的函数。这也是本模块不需要 sidecar 元数据的前提：文件本身就是全部事实。

    收 bytes 是因为**本地导入必须逐字节保真**：用户给的那份文件算出来的指纹，得和复制
    进来之后算出来的一致，否则「同一份结构」立刻变成两份。文本调用方（下载回来的响应
    文本）走同一段编码，不受影响。
    """
    payload = data.encode("utf-8") if isinstance(data, str) else data
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(payload)
    temporary.replace(path)


def _read_structure(path: Path) -> str | None:
    """读本地坐标文件。**读坏了当作没有**——一份半截文件不该把工具永久堵住。"""
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return None
    except UnicodeDecodeError:
        return None


def _relative(path: Path) -> str:
    """相对家目录展示，一律 POSIX 分隔符——反斜杠容易被原样抄进别处去拼接。"""
    try:
        return "~/" + path.resolve().relative_to(Path.home().resolve()).as_posix()
    except ValueError:
        return path.as_posix()


# ---------------------------------------------------------------------------
# 摘要渲染
# ---------------------------------------------------------------------------
def _span(chain: ChainFacts) -> str:
    if chain.first_residue is None:
        return "无观测残基"
    return f"{chain.first_residue}–{chain.last_residue}"


def _chain_line(chain: ChainFacts) -> str:
    """一条链一行。**三种链的措辞完全不同**，因为它们对下一步的意义不同：

    - 非聚合物链（糖链、孤立配体）：不是可对接的肽链
    - 没写 SEQRES 的聚合物链：观测到了残基，但无从比较缺口
    - 常规聚合物链：声明 vs 观测，缺口数是最要紧的那个数字
    """
    if not chain.is_polymer:
        return f"链 {chain.chain_id}：非聚合物（{chain.atom_count} 原子，全为杂原子）"

    atom_text = f"{chain.atom_count} 原子"
    if chain.seqres_length is None:
        return (
            f"链 {chain.chain_id}：未声明 SEQRES · 观测到 {chain.observed_residues} 残基"
            f"（{_span(chain)}）· {atom_text}"
        )

    gap = chain.missing or 0
    # 「缺 N 个残基」是这一行里最要紧的信息，不能因为 N 是 0 就变成一句模糊的好话
    gap_text = f"缺 {gap} 个残基（无序或解析不清）" if gap else "无缺口"
    return (
        f"链 {chain.chain_id}：声明 {chain.seqres_length} 残基 · "
        f"观测到 {chain.observed_residues}（{_span(chain)}）· {atom_text} · {gap_text}"
    )


def _chain_lines(
    chains: tuple[ChainFacts, ...],
    *,
    limit: int,
    omitted: str = "",
) -> list[str]:
    """列出链，超上限时**说明略去了几条**。

    略过而不吭声是这一层最容易犯的错：读者会以为「这份结构就这几条链」，然后在准备
    受体时选了一条不属于最近邻的链。说了「另有 N 条」至少让人知道要去找。
    """
    lines = [f"  {_chain_line(chain)}" for chain in chains[:limit]]
    extra = len(chains) - limit
    if extra > 0:
        lines.append(
            f"  （另有 {extra} 条链未列出{omitted}；完整链清单在条目 meta 里，"
            "用 registry(handles=[…]) 展开）"
        )
    return lines


def _format_counts(items: tuple[tuple[str, int], ...], *, limit: int) -> str:
    shown = "、".join(f"{name}×{count}" for name, count in items[:limit])
    extra = len(items) - limit
    return f"{shown} 等 {extra} 种" if extra > 0 else shown


def _render(
    facts: StructureFacts,
    *,
    path: Path,
    fingerprint: str,
    origin: str,
    registered: str,
    size: int,
    label: str | None = None,
) -> str:
    """给模型看的摘要。**下载来的与本地导入的走同一段代码**。

    `label` 是首行那个「这套坐标是谁」的标识：远端来的写 `PDB 1M17`，本地导入的写
    文件里的编号（有的话）或「本地结构」。两类来源的事实字段完全一样，差别只在这一个
    词上——那就不该有第二份渲染函数。
    """
    head = label if label else (f"PDB {facts.pdb_id}" if facts.pdb_id else "结构")
    resolution = f" · {facts.resolution:g} Å" if facts.resolution is not None else ""
    lines = [
        f"{head} · {facts.method or '方法未知'}{resolution} · "
        f"{len(facts.chains)} 条聚合物链 · 共 {facts.total_atoms} 原子"
    ]
    if facts.title:
        lines.append(f"  标题：{facts.title}")

    meta = " · ".join(
        part
        for part in (
            facts.classification,
            f"沉积于 {facts.deposition_date}" if facts.deposition_date else "",
            f"{facts.models} 套模型（统计只算第一套）" if facts.models > 1 else "",
        )
        if part
    )
    if meta:
        lines.append(f"  {meta}")

    lines.extend(_chain_lines(facts.chains, limit=MAX_CHAINS_IN_DIGEST))
    lines.extend(
        _chain_lines(
            facts.hetero_chains,
            limit=MAX_HETERO_CHAINS_IN_DIGEST,
            omitted="（糖链 / 离子 / 游离配体——通常不是对接要用的链）",
        )
    )

    if facts.ligands:
        lines.append(
            f"  配体（非水杂原子，{len(facts.ligands)} 种）："
            f"{_format_counts(facts.ligands, limit=MAX_LIGANDS_IN_DIGEST)}"
        )
    else:
        lines.append("  配体：没有非水杂原子——这套结构里没有可借用的共晶配体")
    if facts.modified:
        lines.append(
            f"  修饰残基（属于聚合物，别当成配体删）："
            f"{_format_counts(facts.modified, limit=MAX_LIGANDS_IN_DIGEST)}"
        )
    if facts.water_atoms:
        lines.append(f"  水：{facts.water_atoms} 个原子（准备受体时默认去掉）")
    if facts.alt_locs:
        lines.append(f"  交替构象标记：{'/'.join(facts.alt_locs)}（准备受体时要选定一个）")
    if not facts.title and not facts.method:
        # 空着不说，读者会以为「标题没解析出来」是工具的问题；而它往往是文件本身
        # 就没有这些段——同源建模、AlphaFold 输出、冷冻电镜的局部重建都这样
        lines.append(
            "  这份文件没有 HEADER / TITLE / EXPDTA 段（建模与预测输出的常见情况）："
            "标题、方法、分辨率无从得知，上面的链与原子统计是直接从坐标算出来的"
        )

    lines.append(f"  → {origin} {_relative(path)}（{size / 1024:.0f} KB，指纹 {fingerprint}）")
    lines.append(f"  → {registered}")
    lines.append(
        "  准备受体时必须显式指定用哪条链——上面这份链清单要留着看。同源二聚体会给出"
        "几条几乎一样的链，选错不报错，只是口袋没了。"
    )
    return "\n".join(lines)


def _entry_summary(facts: StructureFacts, *, source: str = "rcsb", label: str = "") -> str:
    """登记表条目的一行摘要。它会被别的工具在列表里复读，所以要能独立读懂。

    `source` 进摘要而不只进 meta：列表里可能同时躺着「远端取的 1M17」和「本地导入的
    突变体」，而它们都是 receptor、都是 stage="raw"，只靠序号分不出哪个是哪个。
    预测模型的编号（`AF-P00533-F1`）不是 PDB 编号，所以由调用方用 `label` 顶掉
    「原始结构 PDB …」那半句——`pdb_id` 对它来说是空的。
    """
    head = label or (f"原始结构 PDB {facts.pdb_id}" if facts.pdb_id else "原始结构（本地文件）")
    parts = [head, facts.method or "方法未知"]
    if source != "rcsb":
        parts.append(f"来源 {source}")
    if facts.resolution is not None:
        parts.append(f"{facts.resolution:g} Å")
    parts.append(f"{len(facts.chains)} 链")
    if facts.ligands:
        parts.append("配体 " + "/".join(name for name, _ in facts.ligands[:3]))
    return " · ".join(parts)


def _entry_meta(
    facts: StructureFacts,
    path: Path,
    *,
    source: str = "rcsb",
    source_url: str = "",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """挂在登记表条目上的结构化字段。

    链的**完整**清单放在这里（摘要里只放条数与配体名）：准备受体要按链选，而 meta 是
    那份清单在工具返回值之外的唯一去处——登记表存档里存的就是它，所以刷新一次会话、
    隔天再来，链清单仍然在。

    `stage="raw"` 是给「准备后的受体」留的对照位：两者都是 receptor 类型、在列表里
    长得差不多，而「哪个能直接喂给对接」是模型最容易搞错的一件事。准备后的受体用
    `stage="prepared"`。

    `source_url` 对本地导入是空的，此时**不写这个键**而不是写空串：一个空 URL 在界面
    上会渲染成可点的空链接，而「没有来源页」才是事实。
    """
    try:
        retrieved_at = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    except OSError:
        retrieved_at = ""
    meta: dict[str, Any] = {
        "source": source,
        "pdb_id": facts.pdb_id,
        "stage": "raw",
        "format": "pdb",
        "title": facts.title,
        "classification": facts.classification,
        "deposition_date": facts.deposition_date,
        "method": facts.method,
        "resolution": facts.resolution,
        "models": facts.models,
        "chains": [
            {
                "chain_id": chain.chain_id,
                "polymer": chain.is_polymer,
                "seqres_length": chain.seqres_length,
                "observed_residues": chain.observed_residues,
                "missing_residues": chain.missing,
                "first_residue": chain.first_residue,
                "last_residue": chain.last_residue,
                "atom_count": chain.atom_count,
            }
            for chain in (*facts.chains, *facts.hetero_chains)
        ],
        "ligands": [name for name, _ in facts.ligands],
        "modified_residues": [name for name, _ in facts.modified],
        "water_atoms": facts.water_atoms,
        "alt_locs": list(facts.alt_locs),
        "total_atoms": facts.total_atoms,
        "retrieved_at": retrieved_at,
        "file": _relative(path),
    }
    if source_url:
        meta["source_url"] = source_url
    if extra:
        meta.update(extra)
    return meta


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
class FetchStructureTool(Tool):
    """按 PDB 编号取一套实验结构，登记成 receptor。"""

    spec = ToolSpec(
        name="fetch_structure",
        description=(
            "这个 PDB 条目里有什么，坐标能不能直接用于对接？\n"
            "输入：pdb_id 填四位条目号，必须来自 target_lookup 的结果；refresh=true 才重新下载。\n"
            "输出：坐标写盘并登记成状态 raw 的受体，返回方法、分辨率、每条链的残基范围、共晶配体、水与交替构象。\n"
            "边界：UniProt 编号与 AlphaFold 编号都不是条目号；大条目只提供 mmCIF，本机没有 gemmi 时会明确报错。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "pdb_id": {
                    "type": "string",
                    "description": "四位的 PDB 条目编号，例如 1M17（大小写不敏感）",
                },
                "refresh": {
                    "type": "boolean",
                    "description": "true 时忽略本地文件强制重新下载（认为远端条目已修订时才用）",
                },
            },
            "required": ["pdb_id"],
        },
    )
    primary_argument = "pdb_id"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：load_structure(source=pdb) 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        try:
            code = normalize_pdb_id(str(arguments.get("pdb_id") or ""))
        except ValueError as error:
            return ToolResult(output=str(error), failed=True)

        refresh = bool(arguments.get("refresh"))
        path = _structure_path(code)

        text = None if refresh else await asyncio.to_thread(_read_structure, path)
        # 读盘时也要认得出「这份是从 mmCIF 转来的」：那行 REMARK 就在正文里，
        # 不另存旁挂文件（见 CIF_CONVERTED_MARKER 的说明）。
        source_format = _source_format(text) if text else ""
        if text is None:
            try:
                text, source_format = await asyncio.to_thread(
                    _download, code, timeout=DOWNLOAD_TIMEOUT
                )
            except http.RetryableToolError as error:
                return error.as_result()
            except http.ToolError as error:
                return error.as_result()
            try:
                await asyncio.to_thread(_write_structure, path, text)
            except OSError as error:
                return ToolResult(
                    output=f"写盘 {_relative(path)} 失败（{type(error).__name__}：{error}）",
                    failed=True,
                )
            origin = "已下载并写盘"
        else:
            origin = "读自本地文件（未联网；需要刷新用 refresh=true）"

        facts = await asyncio.to_thread(parse_pdb, text, pdb_id=code)
        # 指纹从内存里的文本算，不再读一遍文件：_write_structure 用字节写入，两者必然
        # 一致（见那里的说明），所以这不会让同一份结构算出两个指纹。
        fingerprint = await asyncio.to_thread(fingerprint_text, text)
        size = len(text.encode("utf-8"))

        # 登记而不是每次新建：同一个编号被反复取用是常态（换着问链、问配体）。
        # include_archived 是必要的：切换受体会把旧条目移出默认视图，那时若看不见它，
        # 同一份结构会被重复登记一份——而重复的受体条目会让「产物属于哪个受体」变形。
        existing = await asyncio.to_thread(
            ledger.find, kind="receptor", fingerprint=fingerprint, include_archived=True
        )
        if existing:
            registered = f"登记表里已有同一份：{existing[0].handle}（未重复登记）"
        else:
            entry = await asyncio.to_thread(
                ledger.add,
                "receptor",
                path=path,
                summary=_entry_summary(facts),
                fingerprint=fingerprint,
                meta=_entry_meta(
                    facts,
                    path,
                    source_url=RCSB_ENTRY_URL.format(pdb_id=code),
                    extra={"source_format": source_format},
                ),
            )
            registered = f"已登记 {entry.handle}"

        return ToolResult(
            output=_render(
                facts,
                path=path,
                fingerprint=fingerprint,
                origin=origin,
                registered=registered,
                size=size,
                label=f"PDB {code}",
            ),
            meta={
                "pdb_id": code,
                "fingerprint": fingerprint,
                "chains": list(facts.polymer_chains),
            },
        )


# ---------------------------------------------------------------------------
# AlphaFold 预测模型
# ---------------------------------------------------------------------------
PLDDT_VERY_LOW = 50.0
PLDDT_LOW = 70.0
PLDDT_CONFIDENT = 90.0
"""pLDDT 的四档，跟 AlphaFold 自己的口径一致（<50 / 50–70 / 70–90 / ≥90）。

**70 是唯一有下游含义的那条线**：低于它的区段不该拿来说明结合——那段坐标本身就是
猜的，而猜出来的形状一样能算出「3.1 Å、两个氢键」，看上去跟真的一样。"""

MIN_LOW_SEGMENT = 10
"""低置信区段至少要连续这么多残基才报出来。

短于此的多半是 loop 上的一个转角；把它们逐条列出来，真正要紧的那几段
（整个结构域、整条末端尾巴）就会被挤到看不见的地方。"""

MAX_LOW_SEGMENTS = 3


@dataclass(frozen=True)
class PlddtFacts:
    """逐残基 pLDDT 的汇总。**不是**从接口的 globalMetricValue 抄的——那个数只覆盖
    整个模型，回答不了「我要用的这段残基可不可信」。"""

    residues: int
    mean: float
    very_low: float
    low: float
    confident: float
    very_high: float
    segments: tuple[tuple[str, int, int, int, float], ...]
    """`(链, 起始残基, 结束残基, 残基数, 均值)`，按长度降序，最多 `MAX_LOW_SEGMENTS` 段。"""


def _plddt_facts(text: str) -> PlddtFacts | None:
    """从 AlphaFold 的 PDB 里读逐残基 pLDDT。

    **按 CA 取、按残基去重**：一个残基十几个原子共用同一个 B 因子，按原子平均等于
    按侧链长度加权，得到的数跟 AlphaFold 自己报的 globalMetricValue 对不上；按残基
    平均才是同一个口径。没有 CA 的文件返回 None，由调用方跳过这一段——
    报一个 0 会被读成「置信度极低」，那是另一个意思。
    """
    per_residue: dict[tuple[str, int], float] = {}
    for line in text.splitlines():
        if line[:6] != "ATOM  " or line[ATOM_NAME].strip() != "CA":
            continue
        try:
            value = float(line[ATOM_B_FACTOR])
        except (IndexError, ValueError):
            continue
        try:
            number = int(line[ATOM_RESIDUE_NUMBER])
        except ValueError:
            continue
        per_residue.setdefault((line[ATOM_CHAIN], number), value)
    if not per_residue:
        return None

    values = list(per_residue.values())
    total = len(values)

    def share(below: float, above: float) -> float:
        return sum(1 for value in values if below <= value < above) / total

    segments: list[tuple[str, int, int, int, float]] = []
    for chain in sorted({chain for chain, _ in per_residue}):
        numbers = sorted(number for key, number in per_residue if key == chain)
        run: list[tuple[int, float]] = []

        def close(current: list[tuple[int, float]], chain_id: str = chain) -> None:
            if len(current) < MIN_LOW_SEGMENT:
                return
            segments.append(
                (
                    chain_id,
                    current[0][0],
                    current[-1][0],
                    len(current),
                    sum(score for _, score in current) / len(current),
                )
            )

        for number in numbers:
            score = per_residue[(chain, number)]
            if score < PLDDT_LOW and run and number == run[-1][0] + 1:
                run.append((number, score))
                continue
            close(run)
            run = [(number, score)] if score < PLDDT_LOW else []
        close(run)

    segments.sort(key=lambda item: (-item[3], item[0], item[1]))
    return PlddtFacts(
        residues=total,
        mean=sum(values) / total,
        very_low=share(0.0, PLDDT_VERY_LOW),
        low=share(PLDDT_VERY_LOW, PLDDT_LOW),
        confident=share(PLDDT_LOW, PLDDT_CONFIDENT),
        very_high=sum(1 for value in values if value >= PLDDT_CONFIDENT) / total,
        segments=tuple(segments[:MAX_LOW_SEGMENTS]),
    )


def _plddt_lines(facts: PlddtFacts | None) -> list[str]:
    if facts is None:
        return ["  pLDDT：这份坐标里没有 CA 原子，读不出置信度"]
    lines = [
        f"  pLDDT（按 CA 逐残基，{facts.residues} 个）：均值 {facts.mean:.1f} · "
        f"<50 {facts.very_low * 100:.0f}% · 50–70 {facts.low * 100:.0f}% · "
        f"70–90 {facts.confident * 100:.0f}% · ≥90 {facts.very_high * 100:.0f}%"
    ]
    if facts.segments:
        listed = "、".join(
            f"链 {chain} {start}–{end}（{count} aa，均值 {mean:.0f}）"
            for chain, start, end, count, mean in facts.segments
        )
        lines.append(f"  低置信区段（pLDDT<70 且连续 ≥{MIN_LOW_SEGMENT} 残基）：{listed}")
        lines.append(
            "  这些区段里没有可信构象：不要用它们解释结合，也别按它们划盒子"
            "（口袋残基先看它在这个列表里占了多少）。"
        )
    else:
        lines.append(f"  低置信区段：没有连续 ≥{MIN_LOW_SEGMENT} 残基的 <70 区段")
    return lines


def _af_path(entry_id: str) -> Path:
    """预测模型的本地缓存。文件名就是模型编号（`AF-P00533-F1.pdb`）。"""
    return structure_dir() / f"{UNSAFE_STEM.sub('_', entry_id)}.pdb"


def _af_accession(raw: str) -> str:
    """把用户/模型交上来的东西收敛成 UniProt 编号。

    两种写法都收：`P00533` 与 `AF-P00533-F1`。**在联网之前就拦**——
    交上来基因名（EGFR）或 PDB 编号（1M17）时，AFDB 只会回一个 404，
    而那条错说不清该怎么办。
    """
    text = str(raw).strip().upper()
    match = AF_ENTRY_PATTERN.match(text)
    if match:
        text = match.group(1)
    return uniprot.normalize_accession(text)


def _af_entries(accession: str) -> list[dict[str, Any]]:
    """按编号列出 AlphaFold DB 的模型。一次请求就够——它同时给出同工型与片段。"""
    try:
        payload = http.get_json(f"{ALPHAFOLD_API}/{accession}", timeout=DOWNLOAD_TIMEOUT)
    except http.NotFound:
        raise http.ToolError(
            f"AlphaFold DB 里没有 {accession} 这个条目。先确认它确实是 UniProt 编号"
            "（target_lookup 按编号查的返回值里会写这个靶点有没有 AlphaFold 模型）"
        ) from None
    if not isinstance(payload, list) or not payload:
        raise http.ToolError(
            f"{accession} 在 AlphaFold DB 里没有可用模型。少于 16 个残基的肽段、"
            "超长蛋白与被撤下的条目都不建模——这时只能用实验结构（load_structure(source=pdb)），"
            "或自备同源模型后 load_structure(source=file)"
        )
    return [item for item in payload if isinstance(item, dict)]


def _pick_entry(entries: Sequence[dict[str, Any]], accession: str) -> dict[str, Any]:
    """从同一条编号的多个模型里挑一个。

    **必须是精确的那个编号**：一个 UniProt 编号会回来好几个条目（同工型 `-2` / `-3`、
    超长蛋白的片段 `-F1` / `-F2`）。按「第一个」拿，遇到同工型排在前面时会静默地给
    模型换一条序列——对接算出来的一切都不再对应这个靶点。
    """
    wanted = f"AF-{accession}-F1"
    for item in entries:
        if str(item.get("entryId") or "") == wanted:
            return item
    for item in entries:
        if str(item.get("entryId") or "").endswith("-F1"):
            return item
    return entries[0]


def _af_fragment_count(entries: Sequence[dict[str, Any]], accession: str) -> int:
    """同一条编号被切成几个片段模型（超长蛋白才有）。"""
    pattern = re.compile(rf"^AF-{re.escape(accession)}-F(\d+)$")
    counts = [
        int(match.group(1))
        for item in entries
        if (match := pattern.match(str(item.get("entryId") or "")))
    ]
    return max(counts) if counts else 1


def _af_download(entry: dict[str, Any], *, timeout: float) -> tuple[str, str]:
    """取坐标文本，返回 `(PDB 文本, 原始格式)`。

    优先 `pdbUrl`；它缺失或取回来不是坐标（CDN 偶尔回一页 HTML）时退回 `cifUrl`
    现场用 gemmi 转——与实验结构那条路完全一样的两档处理。
    """
    pdb_url = str(entry.get("pdbUrl") or "")
    if pdb_url:
        text = http.get_text_or_none(
            pdb_url, {}, timeout=timeout, headers={"Accept": "text/plain"}
        )
        if text is not None and ("ATOM  " in text or "HETATM" in text):
            return text, "PDB"

    cif_url = str(entry.get("cifUrl") or "")
    if not cif_url:
        raise http.ToolError(
            "AlphaFold DB 的元数据里没有可下载的坐标地址（pdbUrl / cifUrl 都为空）。"
            "这多半是接口改版；要现在就用，去条目页手动下载后走 load_structure(source=file)"
        )
    cif_text = http.get_text_or_none(
        cif_url, {}, timeout=timeout, headers={"Accept": "text/plain"}
    )
    if cif_text is None:
        raise http.ToolError(
            f"下载 {cif_url} 失败（404）。这个条目的坐标文件可能已被撤下，"
            "换一个编号或用实验结构"
        )
    try:
        return _cif_to_pdb(cif_text), "mmCIF"
    except ImportError:
        raise DependencyError(
            "这个模型超出 PDB 格式上限，AlphaFold DB 只提供 mmCIF，而受体准备读不了 "
            "mmCIF。装上化学依赖（gemmi，见 requirements.txt）后重试"
        ) from None
    except Exception as error:
        raise http.ToolError(
            f"把 {cif_url} 转成 PDB 失败（{type(error).__name__}：{error}）。"
            "换一个编号，或手动下载转换后走 load_structure(source=file)"
        ) from None


class FetchAlphafoldTool(Tool):
    """按 UniProt 编号取 AlphaFold 预测模型，登记成一个原始受体。"""

    spec = ToolSpec(
        name="fetch_alphafold",
        description=(
            "这个靶点有没有 AlphaFold 预测模型，模型可不可信？\n"
            "输入：uniprot_id 填 UniProt 编号或 AF- 编号；refresh=true 会连坐标一起重下。\n"
            "输出：只取 AF-<编号>-F1，写盘并登记成状态 raw 的受体，附逐残基 pLDDT 与低置信区。\n"
            "边界：这是预测结构，没有配体、水与分辨率；口袋残基的 pLDDT 普遍低于 70 时，位姿只能当排序参考。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "uniprot_id": {
                    "type": "string",
                    "description": "UniProt 编号（P00533）或模型编号（AF-P00533-F1）",
                },
                "refresh": {
                    "type": "boolean",
                    "description": "true 时忽略本地坐标重新下载（AFDB 发了新版本才用）",
                },
            },
            "required": ["uniprot_id"],
        },
    )
    primary_argument = "uniprot_id"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：load_structure(source=alphafold) 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        try:
            accession = _af_accession(str(arguments.get("uniprot_id") or ""))
        except ValueError as error:
            return ToolResult(output=str(error), failed=True)

        try:
            entries = await asyncio.to_thread(_af_entries, accession)
        except http.RetryableToolError as error:
            return error.as_result()
        except http.ToolError as error:
            return error.as_result()

        model = _pick_entry(entries, accession)
        entry_id = str(model.get("entryId") or f"AF-{accession}-F1")
        version = model.get("latestVersion")
        path = _af_path(entry_id)

        refresh = bool(arguments.get("refresh"))
        text = None if refresh else await asyncio.to_thread(_read_structure, path)
        source_format = _source_format(text) if text else ""
        if text is None:
            try:
                text, source_format = await asyncio.to_thread(
                    _af_download, model, timeout=DOWNLOAD_TIMEOUT
                )
            except http.RetryableToolError as error:
                return error.as_result()
            except http.ToolError as error:
                return error.as_result()
            try:
                await asyncio.to_thread(_write_structure, path, text)
            except OSError as error:
                return ToolResult(
                    output=f"写盘 {_relative(path)} 失败（{type(error).__name__}：{error}）",
                    failed=True,
                )
            origin = "已下载并写盘"
        else:
            origin = "读自本地缓存（未重新下载；要换版本用 refresh=true）"

        facts = await asyncio.to_thread(parse_pdb, text)
        # AF 的 PDB 没有 EXPDTA 段，直接解析会得到「方法未知」。填上这一句是为了
        # 让列表、meta 与后续会话都看得出「这份是算出来的」——那是最容易被忘掉的一条。
        # HEADER 里那个日期也清掉：对实验结构它是沉积日期，对预测模型只是文件生成日期，
        # 印成「沉积于」会把一份算出来的模型说成一条实验记录。
        facts = replace(
            facts,
            method=f"AlphaFold 预测模型 v{version}" if version else "AlphaFold 预测模型",
            deposition_date="",
        )
        plddt = await asyncio.to_thread(_plddt_facts, text)
        fingerprint = await asyncio.to_thread(fingerprint_text, text)
        size = len(text.encode("utf-8"))

        start = model.get("uniprotStart")
        end = model.get("uniprotEnd")
        fragments = _af_fragment_count(entries, accession)

        extra: dict[str, Any] = {
            "source_format": source_format,
            "alphafold_id": entry_id,
            "alphafold_version": version,
            "uniprot_accession": accession,
            "coverage": [start, end] if start and end else None,
            "fragments": fragments,
            "gene": model.get("gene") or "",
            "organism": model.get("organismScientificName") or "",
            "model_created": str(model.get("modelCreatedDate") or "")[:10],
            "plddt_mean": round(plddt.mean, 1) if plddt else None,
        }

        existing = await asyncio.to_thread(
            ledger.find, kind="receptor", fingerprint=fingerprint, include_archived=True
        )
        if existing:
            registered = f"登记表里已有同一份：{existing[0].handle}（未重复登记）"
        else:
            item = await asyncio.to_thread(
                ledger.add,
                "receptor",
                path=path,
                summary=_entry_summary(
                    facts, source="alphafold", label=f"AlphaFold 模型 {entry_id}"
                ),
                fingerprint=fingerprint,
                meta=_entry_meta(
                    facts,
                    path,
                    source="alphafold",
                    source_url=ALPHAFOLD_ENTRY_URL.format(entry_id=entry_id),
                    extra=extra,
                ),
            )
            registered = f"已登记 {item.handle}"

        lines = [
            _render(
                facts,
                path=path,
                fingerprint=fingerprint,
                origin=origin,
                registered=registered,
                size=size,
                label=f"AlphaFold {entry_id}",
            )
        ]
        if start and end:
            created = str(model.get("modelCreatedDate") or "")[:10]
            lines.append(
                f"  覆盖 UniProt {start}–{end} 位"
                f"（{model.get('gene') or accession}，"
                f"{model.get('organismScientificName') or '物种未知'}）"
                + (f"；模型建于 {created}，版本变了坐标也会变" if created else "")
            )
        wanted = f"AF-{accession}-F1"
        if entry_id != wanted:
            lines.append(
                f"  注意：AlphaFold DB 没有 {wanted}，这里给的是 {entry_id}——"
                "先确认这条序列就是你想用的那条（同工型与片段都会走到这里）"
            )
        lines.extend(_plddt_lines(plddt))
        lines.append(
            "  这是预测模型：没有共晶配体可借，detect_pockets 只能等你用 define_pocket 手工给"
            "盒子或残基；评估里的几何检查能跑，但它说明不了构象对不对。"
        )
        if fragments > 1:
            lines.append(
                f"  这个蛋白超出单模型上限，AFDB 把它切成 {fragments} 段；本工具只取第 1 段，"
                "其余片段本应用取不到——要全长得自己下载后逐段 load_structure(source=file)。"
            )

        return ToolResult(
            output="\n".join(lines),
            meta={
                "alphafold_id": entry_id,
                "fingerprint": fingerprint,
                "plddt_mean": round(plddt.mean, 1) if plddt else None,
                "chains": list(facts.polymer_chains),
            },
        )


# ---------------------------------------------------------------------------
# 本地导入
# ---------------------------------------------------------------------------
def _import_name(source: Path, facts: StructureFacts) -> str:
    """给复制进来的文件起名。

    能从 `HEADER` 认回条目编号就用编号——从 RCSB 官网手下的文件都带着它，用编号当名字
    可以直接对上「这套结构是哪个条目」。认不出来才退回原文件名。
    """
    if facts.pdb_id:
        return facts.pdb_id
    stem = UNSAFE_STEM.sub("_", source.stem).strip("._-")
    return stem or "imported"


def _import_target(directory: Path, name: str, payload: bytes) -> Path:
    """挑一个写盘位置。

    同名且**内容相同** → 复用：同一个文件被导入两次是常态（换个会话再导一次、或者用户
    重跑了一遍自己的建模流程），这时不该在磁盘上留下第二份。

    同名但内容不同 → 加序号，**绝不覆盖**。覆盖掉的是另一个结构，而它在登记表里还有
    条目——那条条目会变成 stale，而用户回到磁盘上已经找不到原来那份了。
    """
    directory.mkdir(parents=True, exist_ok=True)
    candidate = directory / f"{name}.pdb"
    if candidate.exists():
        try:
            if candidate.read_bytes() == payload:
                return candidate
        except OSError:
            # 读不了（占用中、权限）就当作「内容不同」，走加序号那条路
            pass
        for index in range(1, 1000):
            candidate = directory / f"{name}-{index}.pdb"
            if not candidate.exists():
                return candidate
        raise http.ToolError(
            f"{directory} 下已经有 {name}.pdb 到 {name}-999.pdb 这一批同名文件，"
            "无法安全写盘。请清理这个目录，或把要导入的文件改个名字"
        )
    return candidate


def _check_importable(source: Path) -> bytes:
    """读入并做**格式与体量的准入检查**，返回原始字节。

    三样都要在解析之前挡住，理由各不相同：

    - 目录 / 不存在 / 读不动：路径错，早点说清楚，别让它变成解析出来的空结构
    - 扩展名不在白名单：**认得出的**（mmCIF）单独给一条可操作的错，其余列出能收的
    - 体量超限：PDB 文本格式顶格约 8 MB，超得太多基本是别的文件改了后缀。放它进来的
      后果是解析安静地只读到开头一部分，然后登记成一个「有链、但少了一大截」的受体
      ——比直接拒绝危险得多
    """
    try:
        if not source.exists():
            log_read(source, purpose="import.structure", ok=False, detail="文件不存在")
            raise http.ToolError(
                f"找不到文件 {source}。请用**绝对路径**，并确认它在这台机器上"
                "（登记表里已有的结构请直接用 handle，不要再传路径）"
            )
        if source.is_dir():
            log_read(source, purpose="import.structure", ok=False, detail="是目录")
            raise http.ToolError(
                f"{source} 是一个目录。导入要的是**一个坐标文件**——"
                "若这是一份准备后的受体产物，它已经作为 receptor 条目登记过，"
                "用 registry 找到它的 handle 即可"
            )
        payload = source.read_bytes()
        log_read(source, purpose="import.structure", size=len(payload))
    except http.ToolError:
        raise
    except OSError as error:
        log_read(source, purpose="import.structure", ok=False, detail=f"{type(error).__name__}：{error}")
        raise http.ToolError(f"读不到 {source}（{type(error).__name__}：{error}）") from error

    suffix = source.suffix.lower()
    if suffix in MMCIF_SUFFIXES:
        raise http.ToolError(
            f"{source.name} 是 mmCIF 格式，本工具不收：下游的受体准备读不了 mmCIF。"
            "可行的做法：用 gemmi / PyMOL 之类先转成 .pdb 再导入，"
            "或者换一个同样覆盖这个蛋白的小一些的条目（用 target_lookup 看可用结构清单）"
        )
    if suffix not in PDB_SUFFIXES:
        raise http.ToolError(
            f"{source.name} 的扩展名 {suffix or '（无）'} 不在可导入之列。"
            f"只收 PDB 坐标格式：{' / '.join(sorted(PDB_SUFFIXES))}"
            "（同源建模与 AlphaFold 的输出通常就是 .pdb）"
        )

    if len(payload) > MAX_IMPORT_BYTES:
        raise http.ToolError(
            f"{source.name} 有 {len(payload) / 1024 / 1024:.1f} MB，超过"
            f" {MAX_IMPORT_BYTES / 1024 / 1024:.0f} MB 的上限。PDB 文本格式的原子数上限是"
            " 10 万、对应约 8 MB，所以这么大的「坐标文件」大概率不是坐标文件"
            "（或者是把多条链 / 多套模型堆在一起的文件）。请确认来源"
        )
    if b"\x00" in payload:
        raise http.ToolError(f"{source.name} 里有空字节，它不是文本坐标文件（可能被压缩或加密过）")
    if not payload.strip():
        raise http.ToolError(f"{source.name} 是空文件")
    return payload


def _parse_imported(source: Path, payload: bytes) -> tuple[StructureFacts, str]:
    """解析导入的坐标文件，并挡住「解析得出来但没意义」的几种内容。"""
    text = payload.decode("utf-8", errors="replace")
    if "ATOM  " not in text and "HETATM" not in text:
        raise http.ToolError(
            f"{source.name} 里没有 ATOM / HETATM 记录，读不出任何坐标。"
            f"开头是 {(text.strip()[:80] or '空')!r}——请确认它是 PDB 坐标文件"
            "（HTML 下载页、压缩包、日志文件改了后缀都会长成这样）"
        )
    facts = parse_pdb(text)
    if not facts.chains:
        names = "、".join(name for name, _ in facts.ligands[:5]) or "（无）"
        raise http.ToolError(
            f"{source.name} 里只有杂原子、没有聚合物链（见到的残基：{names}），"
            "它不是一份受体结构。对接的受体需要 ATOM 记录——"
            "如果你手上的是配体文件，它该进的是配体集，不是这里"
        )
    return facts, text


def _label(facts: StructureFacts) -> str:
    """首行那个「这套坐标是谁」的标识。

    认得出编号就报编号（从 RCSB 手下的文件都带 `HEADER`），认不出就明说这是本地结构
    ——**不要编一个空串或占位符**：那是摘要的第一行，模型靠它认「我手上是哪一套」。
    """
    return f"PDB {facts.pdb_id}" if facts.pdb_id else "本地结构（文件里没有条目编号）"


class ImportStructureTool(Tool):
    """导入本机的一个坐标文件，登记成 receptor。**全库两个收路径的动作之一。**"""

    spec = ToolSpec(
        name="import_structure",
        description=(
            "本机这份坐标文件能不能导进来，之前是不是已经导过？\n"
            "输入：path 填本机 .pdb 或 .ent 文件，mmCIF 不收。\n"
            "输出：文件复制进结构目录，登记成状态 raw 的受体；内容相同的不重复登记，直接给出已有编号。\n"
            "边界：导入后一律用 handle，不要再传路径；判重按文件内容，不按文件名。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "本机坐标文件的路径，建议给绝对路径",
                }
            },
            "required": ["path"],
        },
    )
    primary_argument = "path"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：load_structure(source=file) 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        source = Path(str(arguments.get("path") or "")).expanduser()
        try:
            payload = await asyncio.to_thread(_check_importable, source)
            facts, _ = await asyncio.to_thread(_parse_imported, source, payload)
        except http.ToolError as error:
            return ToolResult(output=str(error), failed=True)

        # 指纹算的是**原始字节**：导入这条路要求逐字节保真（见 _write_structure），
        # 用「解码再编码」后的文本算指纹，会在遇到非 UTF-8 字节时（replace 会把它们
        # 变成替代符）让两份不同内容的文件算出同一个指纹。下载那条路用文本算，
        # 因为它本来就是文本，而且写盘走同一段编码。
        fingerprint = await asyncio.to_thread(fingerprint_bytes, payload)
        size = len(payload)

        # 先按指纹查重再写盘：重复导入是常态（换个会话、重跑一遍建模流程），
        # 而每导一次就在磁盘上多留一份拷贝，久了没人分得清哪份是哪次的结果。
        # include_archived 与 load_structure(source=pdb) 同理：切换受体后旧条目会移出默认视图。
        existing = await asyncio.to_thread(
            ledger.find, kind="receptor", fingerprint=fingerprint, include_archived=True
        )
        if existing:
            return ToolResult(
                output=_render(
                    facts,
                    path=existing[0].path or source,
                    fingerprint=fingerprint,
                    origin=(
                        f"内容与登记表里已有的 {existing[0].handle} 完全相同"
                        "（未复制、未重复登记）"
                    ),
                    registered=f"继续用 {existing[0].handle} 即可",
                    size=size,
                    label=_label(facts),
                ),
                meta={"handle": str(existing[0].handle), "fingerprint": fingerprint},
            )

        try:
            target = await asyncio.to_thread(
                _import_target, structure_dir(), _import_name(source, facts), payload
            )
            await asyncio.to_thread(_write_structure, target, payload)
        except http.ToolError as error:
            return ToolResult(output=str(error), failed=True)
        except OSError as error:
            return ToolResult(
                output=f"写盘结构目录失败（{type(error).__name__}：{error}）",
                failed=True,
            )

        resolved_source = await asyncio.to_thread(source.resolve)
        entry = await asyncio.to_thread(
            ledger.add,
            "receptor",
            path=target,
            summary=_entry_summary(facts, source="local"),
            fingerprint=fingerprint,
            meta=_entry_meta(
                facts,
                target,
                source="local",
                extra={"imported_from": str(resolved_source)},
            ),
        )
        return ToolResult(
            output=_render(
                facts,
                path=target,
                fingerprint=fingerprint,
                origin=f"已复制进结构目录并写盘（原文件 {source} 未被动过）",
                registered=f"已登记 {entry.handle}",
                size=size,
                label=_label(facts),
            ),
            meta={"handle": str(entry.handle), "fingerprint": fingerprint},
        )


# ---------------------------------------------------------------------------
# 结构质量评估
# ---------------------------------------------------------------------------
METALS = frozenset(
    {"NA", "K", "MG", "CA", "MN", "FE", "ZN", "CU", "CO", "NI", "CD", "HG", "CS", "RB",
     "SR", "BA", "YB", "GD", "SM", "EU", "AU", "AG", "PT", "MO", "W"}
)
"""金属离子。它们不是配体，但会占住口袋，也会让 `strip_hetero` 产生歧义。"""

GOOD_RESOLUTION = 2.5
POOR_RESOLUTION = 3.5
MAX_MISSING_SHOWN = 5


def _coordinate_path(entry: Any) -> Path | None:
    """受体条目对应的坐标文件。

    **在函数体里导入 `export`**：`export` 顶层就 import 了本模块，顶层反过来 import
    会成环。这条路径（raw 是文件本身、prepared 是目录里的 `receptor.pdb`）与
    `write_run` 用的是同一份实现，不在这里另写一份。
    """
    from . import export

    return export._receptor_coordinate(entry)


def _metals(text: str) -> list[tuple[str, int]]:
    """金属离子 → 原子数。按元素列判，不看残基名（名字可以是 ZN、ZN2、NA…）。"""
    from . import pdbtext

    counts: dict[str, int] = {}
    try:
        document = pdbtext.parse(text)
    except Exception:
        return []
    for atom in document.atoms:
        if not atom.is_hetero:
            continue
        element = (atom.element or atom.resname).strip().upper()
        if element in METALS:
            counts[element] = counts.get(element, 0) + 1
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))


def _render_assessment(
    *,
    label: str,
    facts: Any,
    metals: Sequence[tuple[str, int]],
    path: Path,
) -> str:
    lines = [f"结构评估：{label}"]
    method = facts.method or "未知"
    resolution = f"{facts.resolution:.2f} Å" if facts.resolution else "无（NMR / 电镜的常见情况）"
    lines.append(f"方法：{method}；分辨率：{resolution}；模型套数：{facts.models}（统计只算第一套）。")
    lines.append(f"原子数：{facts.total_atoms}；水原子：{facts.water_atoms}。")

    polymer = facts.polymer_chains
    lines.append(f"聚合物链：{'、'.join(polymer) if polymer else '（没有）'}")
    for chain in facts.chains:
        missing = chain.missing
        if missing is None:
            gap = "缺失残基：无法判断（这份文件没有 SEQRES）"
        elif missing == 0:
            gap = "缺失残基：0（声明与观测一致）"
        else:
            gap = (
                f"缺失残基：{missing}（声明 {chain.seqres_length}、观测 "
                f"{chain.observed_residues}；缺口＝对接用不上的那几段）"
            )
        span = (
            f"{chain.first_residue}–{chain.last_residue}"
            if chain.first_residue is not None
            else "无观测"
        )
        lines.append(f"  {chain.chain_id}：{span}，{gap}")

    if facts.hetero_chains:
        lines.append(
            "只出现在杂原子里的链："
            + "、".join(chain.chain_id for chain in facts.hetero_chains)
            + "（糖链 / 离子 / 孤立配体，不是可对接的肽链）"
        )
    if metals:
        lines.append("金属：" + "、".join(f"{name}×{count}" for name, count in metals))
    # 金属离子也走 HETATM，但把它们列成「共晶配体候选」会误导：它们不是可对接的分子。
    ligands = [item for item in facts.ligands if item[0].upper() not in METALS]
    if ligands:
        lines.append(
            "非水杂原子（共晶配体候选）："
            + "、".join(f"{name}×{count}" for name, count in ligands[:MAX_MISSING_SHOWN])
        )
    if facts.alt_locs:
        lines.append(
            f"交替构象标记：{'、'.join(facts.alt_locs)}（准备受体时要显式选一个）"
        )

    # 结论只给一句，依据写在上面：这句话会被模型直接转述给用户，含糊没有意义。
    if facts.method and "NMR" in facts.method.upper():
        verdict = "NMR 结构：多套模型只算了第一套，对接前先确认想用哪一套构象"
    elif facts.resolution is None:
        verdict = "没有分辨率数据：模型质量无法从文件判断，谨慎使用"
    elif facts.resolution <= GOOD_RESOLUTION:
        verdict = f"分辨率 {facts.resolution:.2f} Å，可用于对接"
    elif facts.resolution <= POOR_RESOLUTION:
        verdict = f"分辨率 {facts.resolution:.2f} Å 偏低，侧链位置不可全信"
    else:
        verdict = f"分辨率 {facts.resolution:.2f} Å 很差，只适合看大致折叠"
    lines.append(f"结论：{verdict}。")
    lines.append(f"坐标文件：{path}")
    return "\n".join(lines)


class LoadStructureTool(Tool):
    """按来源取一套结构：PDB 实验结构、AlphaFold 预测模型或本机文件。"""

    spec = ToolSpec(
        name="load_structure",
        description=(
            "这个 PDB 条目、AlphaFold 模型或本机坐标文件里有什么，坐标能不能直接用于对接？\n"
            "输入：source=pdb 填 pdb_id（四位条目号，来自 target_lookup），可选 refresh；"
            "source=alphafold 填 uniprot_id（UniProt 编号或 AF- 编号），可选 refresh；"
            "source=file 填 path（本机 .pdb 或 .ent，mmCIF 不收）。\n"
            "输出：坐标写盘并登记成状态 raw 的受体；实验结构给方法、分辨率、链与共晶配体，"
            "预测模型给逐残基 pLDDT，本机文件按内容判重且不重复登记。\n"
            "边界：UniProt 编号不是 PDB 条目号；预测结构没有配体与水；导入后一律用 handle，不再传路径。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "enum": ["pdb", "alphafold", "file"],
                    "description": "pdb 取实验结构；alphafold 取预测模型；file 导入本机坐标",
                },
                "pdb_id": {
                    "type": "string",
                    "description": "source=pdb 时必填：四位 PDB 条目编号，例如 1M17（大小写不敏感）",
                },
                "uniprot_id": {
                    "type": "string",
                    "description": "source=alphafold 时必填：UniProt 编号（P00533）或模型编号（AF-P00533-F1）",
                },
                "path": {
                    "type": "string",
                    "description": "source=file 时必填：本机坐标文件路径，建议给绝对路径",
                },
                "refresh": {
                    "type": "boolean",
                    "description": "source=pdb / alphafold 时有效：忽略本地缓存重新下载",
                },
            },
            "required": ["source"],
        },
    )
    primary_argument = "pdb_id"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        source = str(arguments.get("source") or "").strip().lower()
        if source == "pdb":
            result = await FetchStructureTool().run(arguments)
        elif source == "alphafold":
            result = await FetchAlphafoldTool().run(arguments)
        elif source == "file":
            result = await ImportStructureTool().run(arguments)
        else:
            return ToolResult(
                output="source 只认 pdb / alphafold / file：实验结构用 pdb，预测模型用 alphafold，本机文件用 file。",
                failed=True,
            )
        result.meta["action"] = source
        return result


class AssessStructureTool(Tool):
    """看一套结构能不能用、哪里不能用。"""

    spec = ToolSpec(
        name="assess_structure",
        description=(
            "这套结构的质量够不够用来对接，缺了哪几段？\n"
            "输入：structure 填结构或受体的 handle。\n"
            "输出：实验方法、分辨率、模型套数、每条链声明与观测的残基范围、缺口、金属离子、共晶配体与交替构象。\n"
            "边界：没有 SEQRES 时缺口写「无法判断」，不报 0；NMR 的多套模型只统计第一套；只读，不登记。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "structure": {
                    "type": "string",
                    "description": "受体 handle（raw 或 prepared 都收）",
                },
            },
            "required": ["structure"],
            "additionalProperties": False,
        },
    )
    primary_argument = "structure"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：assess_structure 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        raw = str(arguments.get("structure") or "").strip()
        if not raw:
            return ToolResult(
                output="缺少参数 structure。先 registry 看清有哪份受体。", failed=True
            )
        try:
            entry = ledger.get(raw)
            from vsagent.core.agent.state.ledger import ReceptorHandle, expect_handle

            expect_handle(entry, ReceptorHandle, "structure")
        except Exception as error:
            return ToolResult(output=str(error), failed=True)
        path = _coordinate_path(entry)
        if path is None:
            return ToolResult(
                output=(
                    f"{entry.handle} 找不到坐标文件（准备产物不完整？）。"
                    "先 registry(handles=[…]) 看这条登记的是什么。"
                ),
                failed=True,
            )
        try:
            text = await asyncio.to_thread(
                path.read_text, encoding="utf-8", errors="replace"
            )
        except OSError as error:
            return ToolResult(output=f"读坐标失败：{error}", failed=True)

        facts = await asyncio.to_thread(
            parse_pdb, text, pdb_id=str((entry.meta or {}).get("pdb_id") or "")
        )
        metals = await asyncio.to_thread(_metals, text)
        source_format = str((entry.meta or {}).get("source_format") or _source_format(text))
        label = f"{entry.handle} · {facts.pdb_id or path.stem}"
        output = _render_assessment(label=label, facts=facts, metals=metals, path=path)
        if source_format == "mmCIF":
            output += "\n来源格式：mmCIF（本机转换过；原始条目超出 PDB 格式上限）"
        missing_total = sum(chain.missing or 0 for chain in facts.chains)
        unknown = any(chain.missing is None for chain in facts.chains)
        return ToolResult(
            output=output,
            meta={
                "method": facts.method,
                "resolution": facts.resolution,
                "models": facts.models,
                "chains": list(facts.polymer_chains),
                "missing_residues": None if unknown else missing_total,
                "metals": [name for name, _count in metals],
                "source_format": source_format,
            },
        )


class AlignStructuresTool(Tool):
    """把两套结构按 CA 原子叠起来：整体 RMSD、逐残基差值、变换矩阵。只读。"""

    spec = ToolSpec(
        name="align_structures",
        description=(
            "两套结构叠得上不上，哪个残基的位置差得最多？\n"
            "输入：fixed 是参考结构，moving 是要搬过去的那一套；mode 选 chain（默认，"
            "整条链配对）或 residue（只按 residues 里列出的残基配对）。\n"
            "输出：整体 RMSD、差值最大的几个残基、把 moving 搬到 fixed 的 4×4 变换矩阵；"
            "不输出坐标。\n"
            "边界：只按 CA 原子算，不做侧链叠合；两套结构的链序列对不上时明说，"
            "不勉强给一个数。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "fixed": {"type": "string", "description": "参考结构或受体的 handle"},
                "moving": {"type": "string", "description": "要叠到参考上的结构或受体的 handle"},
                "mode": {
                    "type": "string",
                    "enum": ["chain", "residue"],
                    "description": "chain 用整条链的 CA（默认）；residue 只用 residues 列的残基",
                },
                "residues": {
                    "type": "string",
                    "description": "mode=residue 时用：残基号，逗号分隔，例如 745,788,790",
                },
                "top": {
                    "type": "integer",
                    "description": "偏差最大的残基列几个，默认 10，上限 50",
                },
            },
            "required": ["fixed", "moving"],
            "additionalProperties": False,
        },
    )
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：align_structures 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        mode = str(arguments.get("mode") or "chain").strip().lower()
        if mode not in ("chain", "residue"):
            return ToolResult(output=f"mode 只认 chain / residue，收到 {mode!r}", failed=True)
        top = arguments.get("top", 10)
        if isinstance(top, bool) or not isinstance(top, int) or not 1 <= top <= 50:
            return ToolResult(output="top 要在 1 到 50 之间", failed=True)

        fixed_text, failure = await asyncio.to_thread(
            _structure_text, ledger, arguments.get("fixed"), "fixed"
        )
        if failure is not None:
            return failure
        moving_text, failure = await asyncio.to_thread(
            _structure_text, ledger, arguments.get("moving"), "moving"
        )
        if failure is not None:
            return failure

        try:
            from . import align

            fixed_seqs = await asyncio.to_thread(align.sequences, fixed_text)
            moving_seqs = await asyncio.to_thread(align.sequences, moving_text)
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        if not fixed_seqs or not moving_seqs:
            return ToolResult(
                output="有一侧读不出聚合物链，没法按 CA 配对（只有配体或水的坐标不算结构）。",
                failed=True,
            )
        pair = await asyncio.to_thread(align.best_pair, fixed_seqs, moving_seqs)
        assert pair is not None
        fixed_chain, moving_chain, identity, coverage = pair

        try:
            fixed_ca = await asyncio.to_thread(_ca_by_residue, fixed_text, fixed_chain)
            moving_ca = await asyncio.to_thread(_ca_by_residue, moving_text, moving_chain)
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        common = sorted(set(fixed_ca) & set(moving_ca))
        if len(common) < 3:
            return ToolResult(
                output=(
                    f"两条链共同带 CA 的残基只有 {len(common)} 个，叠不起来（至少要 3 个）。"
                    f"配到的链是 {fixed_chain}→{moving_chain}。"
                ),
                failed=True,
            )

        wanted = common
        if mode == "residue":
            numbers = _residue_numbers(arguments.get("residues"))
            if not numbers:
                return ToolResult(
                    output="mode=residue 时 residues 不能为空：写残基号，逗号分隔，例如 745,788,790。",
                    failed=True,
                )
            wanted = [number for number in common if number in numbers]
            missing = sorted(numbers - set(common))
            if len(wanted) < 3:
                return ToolResult(
                    output=(
                        "指定的残基里带 CA 的不足 3 个，叠不起来："
                        f"可用 {len(common)} 个，缺 {', '.join(str(v) for v in missing) or '无'}。"
                    ),
                    failed=True,
                )

        import numpy as np

        def _fit() -> tuple[
            Any,
            tuple[float, ...],
            float,
            dict[int, float],
        ]:
            fixed_xyz = np.array([fixed_ca[number] for number in wanted], dtype=float)
            moving_xyz = np.array([moving_ca[number] for number in wanted], dtype=float)
            matrix, offset, rmsd = align.kabsch(moving_xyz, fixed_xyz)
            moved = (matrix @ moving_xyz.T).T + offset
            deltas = {
                number: float(np.linalg.norm(moved[index] - fixed_xyz[index]))
                for index, number in enumerate(wanted)
            }
            return matrix, offset, rmsd, deltas

        matrix, offset, rmsd, deltas = await asyncio.to_thread(_fit)

        lines = [
            f"叠合 {arguments.get('moving')} 到 {arguments.get('fixed')}："
            f"链 {fixed_chain}→{moving_chain}，按 {len(wanted)} 个 CA 原子，"
            f"整体 RMSD {rmsd:.3f} 埃",
            f"链序列同一性 {identity:.3f}，覆盖 {coverage:.2f}"
            + ("（两侧可能不是同一个蛋白，下面的差值是硬叠出来的）" if identity < 0.5 else ""),
        ]
        ranked = sorted(deltas.items(), key=lambda item: (-item[1], item[0]))
        lines.append(f"差值最大的 {min(top, len(ranked))} 个残基：")
        for number, delta in ranked[:top]:
            lines.append(f"  {fixed_chain}:{number}  {delta:.2f} 埃")
        lines.append("变换矩阵（4×4，把 moving 搬到 fixed）：")
        for row in matrix:
            lines.append("  " + "  ".join(f"{value: .4f}" for value in row))
        lines.append("  " + "  ".join(f"{value: .4f}" for value in offset) + "  0.0000  1.0000")
        lines.append(
            "只读，不出坐标；要出叠合后的图，把这份矩阵交给 write_run 或 visualization。"
        )
        return ToolResult(
            output="\n".join(lines),
            meta={
                "rmsd": round(rmsd, 3),
                "chain": f"{fixed_chain}->{moving_chain}",
                "paired": len(wanted),
                "identity": round(identity, 3),
                "coverage": round(coverage, 2),
                "worst": [
                    {"residue": f"{fixed_chain}:{number}", "delta": round(delta, 3)}
                    for number, delta in ranked[:top]
                ],
            },
        )


def _structure_text(
    ledger: SessionLedger, raw: Any, name: str
) -> tuple[str, ToolResult | None]:
    """把 handle 解成一份坐标文本。受体走准备产物的坐标，结构条目走它自己的文件。"""
    value = str(raw or "").strip()
    if not value:
        return "", ToolResult(output=f"缺少参数 {name}（结构或受体的 handle）", failed=True)
    try:
        entry = ledger.get(value)
    except Exception as error:
        return "", ToolResult(output=str(error), failed=True)

    kind = str(getattr(entry.handle, "kind", ""))
    path: Path | None = None
    if kind == "receptor":
        path = _coordinate_path(entry)
    else:
        candidate = Path(str(entry.path))
        if candidate.is_file():
            path = candidate
        elif candidate.is_dir():
            for filename in ("receptor.pdb", "structure.pdb"):
                if (candidate / filename).is_file():
                    path = candidate / filename
                    break
    if path is None or not path.is_file():
        return "", ToolResult(
            output=f"{name} 指向的条目找不到坐标文件（{value}）。用结构或准备后的受体。",
            failed=True,
        )
    try:
        return path.read_text(encoding="utf-8"), None
    except OSError as error:
        return "", ToolResult(output=f"读坐标失败：{error}", failed=True)


def _ca_by_residue(text: str, chain: str) -> dict[int, tuple[float, float, float]]:
    """指定链上每个残基的 CA 坐标，按残基号索引。"""
    from . import pdbtext

    try:
        document = pdbtext.parse(text)
    except pdbtext.PdbEditError as error:
        raise ToolError(f"坐标解析不了：{error}") from error
    found: dict[int, tuple[float, float, float]] = {}
    for atom in document.atoms:
        if atom.is_hetero or atom.chain != chain or atom.name.strip().upper() != "CA":
            continue
        try:
            number = int(atom.number)
        except ValueError:
            continue
        found.setdefault(number, atom.coord)
    return found


def _residue_numbers(raw: Any) -> set[int]:
    numbers: set[int] = set()
    for piece in str(raw or "").replace("，", ",").split(","):
        text = piece.strip()
        if not text:
            continue
        try:
            numbers.add(int(text))
        except ValueError:
            continue
    return numbers


def domain_tools() -> list[Tool]:
    """这组模块登记的全部工具，按装配顺序。

    取结构只有一个入口，实验结构、预测模型与本机文件靠 source 区分；
    有实验结构时就不该用预测模型，入口说明里写着这个偏好。
    """
    return [
        LoadStructureTool(),
        AssessStructureTool(),
        AlignStructuresTool(),
    ]

if __name__ == "__main__":
    from debug_tools import main

    raise SystemExit(main(__name__, domain_tools()))
