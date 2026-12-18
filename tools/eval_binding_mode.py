"""结合模式推理与构象比较的独立真实任务评测。

不加入 tools/check_all.py，也不写成自动通过判据：脚本只产出可复查的评测记录，
合格与否由人判断。

流程：
1. 每个靶点取若干实验复合物 PDB：第一份建立参考模式，其余作为留出实验构象。
2. 用 PoseResolver 取共晶配体，用 compare_poses 的内核比较留出构象与参考构象，
   记录可比性、空间重叠、原子映射、相互作用与药效特征指标。
3. 可选 --predictions：按 <TARGET>/<PDBID>.pdb 放预测配体位姿；脚本把它与
   对应留出实验构象比较，记录预测与真实构象的指标。
4. 可选 --judgements：JSON 文件写 Agent 给出的关系分类，键为
   "<TARGET>/<PDBID>"，值为 conserved / extended / alternative / unreliable /
   unresolved；脚本按指标给出基线关系并与 Agent 判断做一致性统计。

示例：
    .venv/bin/python tools/eval_binding_mode.py --structures .probe/eval_binding_mode/structures
    .venv/bin/python tools/eval_binding_mode.py --structures DIR --download --output .probe/eval_binding_mode/report.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from vsagent.core.agent.domain import export, http, pdbtext, pose_compare, pose_resolver, products
from vsagent.core.agent.research.research_workspace import ResearchWorkspace
from vsagent.core.agent.state.ledger import SessionLedger, fingerprint_path

DEFAULT_MANIFEST: dict[str, list[str]] = {
    "PTP1B": ["1BZC", "1PTU"],
    "EGFR": ["1M17", "4HJO"],
    "BRD4": ["3MXF", "4NUD"],
}
RCSB_PDB = "https://files.rcsb.org/download/{pdb_id}.pdb"
EVAL_RELATIONS = ("conserved", "extended", "alternative", "unreliable", "unresolved")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="结合模式推理与构象比较的独立真实任务评测（不进入默认判据）"
    )
    parser.add_argument(
        "--structures",
        default=str(PROJECT_ROOT / ".probe" / "eval_binding_mode" / "structures"),
        help="实验复合物 PDB 根目录，按 <TARGET>/<PDBID>.pdb 存放",
    )
    parser.add_argument(
        "--targets",
        default="PTP1B,EGFR,BRD4",
        help="要评测的靶点，逗号分隔；默认 PTP1B,EGFR,BRD4",
    )
    parser.add_argument(
        "--manifest",
        default="",
        help="可选 JSON：靶点到 PDB 编号数组的映射；省略时用内置清单",
    )
    parser.add_argument(
        "--download",
        action="store_true",
        help="缺少 PDB 文件时从 RCSB 下载（真实网络请求，默认关闭）",
    )
    parser.add_argument(
        "--predictions",
        default="",
        help="可选：预测配体位姿目录，按 <TARGET>/<PDBID>.pdb 存放",
    )
    parser.add_argument(
        "--judgements",
        default="",
        help="可选：Agent 关系判断 JSON，键为 <TARGET>/<PDBID>",
    )
    parser.add_argument(
        "--output",
        default=str(PROJECT_ROOT / ".probe" / "eval_binding_mode" / "report.json"),
        help="评测记录输出路径",
    )
    return parser.parse_args()


def _manifest(path: str) -> dict[str, list[str]]:
    if not path:
        return dict(DEFAULT_MANIFEST)
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise SystemExit("--manifest 要写成对象：{靶点: [PDB 编号, ...]}")
    return {str(key): [str(item) for item in value] for key, value in payload.items()}


def _ensure_pdb(root: Path, target: str, pdb_id: str, download: bool) -> Path:
    path = root / target / f"{pdb_id}.pdb"
    if path.is_file():
        return path
    if not download:
        raise FileNotFoundError(
            f"缺少 {path}；先放到该路径，或加 --download 从 RCSB 取"
        )
    text = http.get_text(RCSB_PDB.format(pdb_id=pdb_id))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _largest_ligand(text: str) -> tuple[str, str] | None:
    """返回 (配体选择器, 配体残基名)；选择器按残基名:链:编号。"""
    document = pdbtext.parse(text)
    filtered = export.ligand_groups(document)
    kept = list(filtered.kept)
    if not kept:
        return None
    group = max(kept, key=lambda item: item.size)
    chain, number, _icode, resname = group.key
    selector = f"{resname}:{chain}:{number}"
    return selector, resname


def _baseline_relation(metrics: dict) -> str:
    comparability = dict(metrics.get("comparability") or {})
    if not comparability.get("comparable"):
        return "unreliable"
    values = dict(metrics.get("metrics") or {})
    shape = dict(values.get("shape") or {})
    interaction = dict(values.get("interaction") or {})
    shape_jaccard = shape.get("jaccard")
    ifp = interaction.get("jaccard_ifp")
    shape_value = float(shape_jaccard) if isinstance(shape_jaccard, (int, float)) else 0.0
    ifp_value = float(ifp) if isinstance(ifp, (int, float)) else 0.0
    if shape_value >= 0.6 and ifp_value >= 0.6:
        return "conserved"
    if shape_value >= 0.3 or ifp_value >= 0.3:
        return "extended"
    return "alternative"


def _summary(metrics: dict) -> dict:
    comparability = dict(metrics.get("comparability") or {})
    values = dict(metrics.get("metrics") or {})
    shape = dict(values.get("shape") or {})
    mapping = dict(values.get("mapping") or {})
    interaction = dict(values.get("interaction") or {})
    pharmacophore = dict(values.get("pharmacophore") or {})
    return {
        "comparable": bool(comparability.get("comparable")),
        "mode": str(comparability.get("mode") or ""),
        "shape_jaccard": shape.get("jaccard"),
        "mapping_rmsd": mapping.get("rmsd"),
        "ifp_jaccard": interaction.get("jaccard_ifp"),
        "pharmacophore_matched": pharmacophore.get("matched_count"),
        "pharmacophore_ref_count": pharmacophore.get("ref_feature_count"),
    }


def _predicted_pose(
    ledger: SessionLedger,
    reference_receptor_text: str,
    prediction_path: Path,
    work: Path,
):
    ligand_text = prediction_path.read_text(encoding="utf-8")
    lines = []
    for line in ligand_text.splitlines():
        if not line.startswith(("ATOM", "HETATM")):
            continue
        name = line[12:16]
        resname = "PRD"
        chain = "Z"
        number = " 900"
        lines.append(f"{line[:12]}{name}{line[16]}{resname:>3} {chain}{number} {line[27:]}")
    if not lines:
        raise ValueError(f"{prediction_path} 里没有原子行")
    text = reference_receptor_text.rstrip("\n") + "\n" + "\n".join(lines) + "\n"
    path = work / f"prediction-{prediction_path.stem}.pdb"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    entry = ledger.add(
        "receptor",
        path=path,
        summary=f"预测位姿 {prediction_path.stem}",
        fingerprint=fingerprint_path(path),
        meta={"source": "local", "stage": "raw"},
        link_current_receptor=False,
    )
    return pose_resolver.resolve_pose(
        ledger, None, pose_resolver.PoseRef(source=str(entry.handle), ligand_id="PRD")
    )


def main() -> int:
    args = parse_args()
    structures_root = Path(args.structures).resolve()
    manifest = _manifest(args.manifest)
    targets = [item.strip().upper() for item in args.targets.split(",") if item.strip()]
    output_path = Path(args.output).resolve()
    work = output_path.parent / "run"
    work.mkdir(parents=True, exist_ok=True)
    ledger = SessionLedger(session_id="", snapshot_path=work / "ledger.json")
    workspace = ResearchWorkspace(session_id="", path=work / "objects.json")
    judgements: dict[str, str] = {}
    if args.judgements:
        loaded = json.loads(Path(args.judgements).read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            judgements = {str(key): str(value) for key, value in loaded.items()}

    report: dict = {
        "schema_version": 1,
        "targets": {},
        "consistency": {
            "available": bool(judgements),
            "total": 0,
            "matched": 0,
            "items": [],
        },
    }
    for target in targets:
        pdb_ids = manifest.get(target) or []
        if len(pdb_ids) < 2:
            report["targets"][target] = {
                "status": "skipped",
                "reason": "至少需要两个实验复合物才能建立参考并留出",
            }
            continue
        entries = []
        missing = []
        for pdb_id in pdb_ids:
            try:
                path = _ensure_pdb(structures_root, target, pdb_id, args.download)
            except Exception as error:
                missing.append({"pdb_id": pdb_id, "reason": str(error)})
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            selector = _largest_ligand(text)
            if selector is None:
                missing.append({"pdb_id": pdb_id, "reason": "没有可识别的共晶配体"})
                continue
            entry = ledger.add(
                "receptor",
                path=path,
                summary=f"{target} {pdb_id}",
                fingerprint=fingerprint_path(path),
                meta={"source": "rcsb", "stage": "raw"},
                link_current_receptor=False,
            )
            try:
                pose = pose_resolver.resolve_pose(
                    ledger,
                    workspace,
                    pose_resolver.PoseRef(source=str(entry.handle), ligand_id=selector[0]),
                )
            except Exception as error:
                missing.append({"pdb_id": pdb_id, "reason": f"位姿解析失败：{error}"})
                continue
            entries.append({"pdb_id": pdb_id, "pose": pose, "ligand": selector[0]})
        if len(entries) < 2:
            report["targets"][target] = {
                "status": "skipped",
                "reason": "可用实验复合物少于两个",
                "missing": missing,
            }
            continue
        reference = entries[0]
        cache: dict = {}
        records = []
        for held_out in entries[1:]:
            try:
                metrics = pose_compare.compare(
                    reference["pose"],
                    held_out["pose"],
                    cache=cache,
                )
                record = {
                    "pdb_id": held_out["pdb_id"],
                    "ligand": held_out["ligand"],
                    "status": "ok",
                    "summary": _summary(metrics),
                    "baseline_relation": _baseline_relation(metrics),
                }
            except Exception as error:
                record = {
                    "pdb_id": held_out["pdb_id"],
                    "ligand": held_out["ligand"],
                    "status": "failed",
                    "error": str(error),
                }
            prediction_dir = Path(args.predictions).resolve() if args.predictions else None
            prediction_path = (
                prediction_dir / target / f"{held_out['pdb_id']}.pdb"
                if prediction_dir is not None
                else None
            )
            if prediction_path is not None and prediction_path.is_file():
                try:
                    predicted = _predicted_pose(
                        ledger,
                        reference["pose"].receptor_text,
                        prediction_path,
                        work / "predictions",
                    )
                    prediction_metrics = pose_compare.compare(
                        held_out["pose"], predicted, cache={}
                    )
                    record["prediction_vs_experimental"] = {
                        "status": "ok",
                        "summary": _summary(prediction_metrics),
                        "baseline_relation": _baseline_relation(prediction_metrics),
                    }
                except Exception as error:
                    record["prediction_vs_experimental"] = {
                        "status": "failed",
                        "error": str(error),
                    }
            records.append(record)
            key = f"{target}/{held_out['pdb_id']}"
            if judgements:
                expected = judgements.get(key)
                predicted_relation = record.get("baseline_relation")
                matched = bool(expected) and expected == predicted_relation
                report["consistency"]["total"] += 1
                report["consistency"]["matched"] += int(matched)
                report["consistency"]["items"].append(
                    {
                        "key": key,
                        "agent_relation": expected,
                        "baseline_relation": predicted_relation,
                        "matched": matched,
                    }
                )
        report["targets"][target] = {
            "status": "ok",
            "reference": {
                "pdb_id": reference["pdb_id"],
                "ligand": reference["ligand"],
            },
            "held_out": records,
            "missing": missing,
        }
    consistency = report["consistency"]
    if consistency["total"]:
        consistency["agreement"] = round(
            consistency["matched"] / consistency["total"], 4
        )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    products.write_json_atomic(output_path, report)
    print(f"评测记录已写入 {output_path}")
    for target, item in report["targets"].items():
        if item.get("status") != "ok":
            print(f"  {target}：跳过（{item.get('reason')}）")
            continue
        records = item.get("held_out") or []
        ok = sum(1 for record in records if record.get("status") == "ok")
        print(
            f"  {target}：参考 {item['reference']['pdb_id']}，留出 {len(records)} 个（成功 {ok}）"
        )
    if consistency["total"]:
        print(
            f"  Agent 判断与基线一致：{consistency['matched']}/{consistency['total']}"
            f"（{consistency['agreement']:.0%}）"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
