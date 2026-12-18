from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
from statistics import correlation


def read_table(path: Path, column: str) -> dict:
    from rdkit import Chem
    from rdkit.Chem.Scaffolds import MurckoScaffold

    table = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            mol = Chem.MolFromSmiles(row["smiles"].strip())
            if not mol or not mol.GetNumAtoms():
                raise ValueError(f"{path} 中有无效结构")
            key = Chem.MolToSmiles(mol)
            if key in table:
                raise ValueError(f"{path} 中有重复结构 {key}")
            value = float(row[column]) if column else None
            if column and not math.isfinite(value):
                raise ValueError(f"{path} 中有非有限数")
            table[key] = (MurckoScaffold.MurckoScaffoldSmiles(mol=mol), value)
    if not table:
        raise ValueError(f"{path} 没有记录")
    return table


def metrics(test: dict, pred: dict, keys: list) -> dict:
    if not keys:
        return {"n": 0, "rmse": None, "spearman": None}
    measured = [test[k][1] for k in keys]
    scores = [pred[k][1] for k in keys]
    variable = len(set(scores)) > 1 and len(set(measured)) > 1
    return {
        "n": len(keys),
        "rmse": math.sqrt(sum((a-b)**2 for a, b in zip(measured, scores)) / len(keys)),
        "spearman": correlation(measured, scores, method="ranked") if variable else None,
    }


def evaluate(test: dict, rounds: list) -> list:
    # 与训练切分一致，无环分子归入同一组。
    scaffolds = {v[0] for v in test.values()}
    shared = set(test)
    for name, development, pred in rounds:
        if test.keys() & development.keys() or scaffolds & {v[0] for v in development.values()}:
            raise ValueError(f"{name} 的训练或验证数据与测试结构或骨架重叠")
        if pred.keys() - test.keys():
            raise ValueError(f"{name} 含测试集之外的预测")
        shared.intersection_update(pred)
    return [
        {"round": name, "total": len(test), "coverage": len(pred) / len(test),
         "available": metrics(test, pred, sorted(pred)),
         "paired": metrics(test, pred, sorted(shared))}
        for name, _, pred in rounds
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description="核对固定 Ki 测试集上的跨轮结果。所有 CSV 含 smiles。")
    parser.add_argument("test", type=Path, help="固定测试集，另含 pchembl_value")
    parser.add_argument("--sha256", required=True, help="首轮训练前登记的测试集摘要")
    parser.add_argument("--round", nargs=3, action="append", required=True,
                        metavar=("版本", "训练及验证合并表", "成功预测表"), help="预测表另含 pk")
    args = parser.parse_args()
    if hashlib.sha256(args.test.read_bytes()).hexdigest() != args.sha256:
        raise ValueError("测试集与登记版本不一致")
    test = read_table(args.test, "pchembl_value")
    rounds = [(name, read_table(Path(dev), ""), read_table(Path(pred), "pk"))
              for name, dev, pred in args.round]
    if len({r[0] for r in rounds}) != len(rounds):
        raise ValueError("轮次名称重复")
    print(json.dumps({"sha256": args.sha256, "rounds": evaluate(test, rounds)},
                     ensure_ascii=False, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
