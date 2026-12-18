from pathlib import Path
import runpy
import unittest


ROOT = Path(__file__).resolve().parents[1]
DOMAIN = ROOT / "vsagent/core/agent/domain"
checks = runpy.run_path(str(DOMAIN / "affinity_checks.py"))
score_page = checks["score_page"]
validate = checks["validate_binding_ki"]
evaluate = runpy.run_path(str(ROOT / "tools/check_affinity_rounds.py"))["evaluate"]


class Checks(unittest.TestCase):
    def test_pages(self):
        for n in (1, 499, 500, 501, 2000, 2001):
            records = [{"id": i} for i in range(n)]
            seen = []
            cursor = 0
            while cursor is not None:
                rows, page = score_page(records, cursor, 500)
                seen.extend(rows)
                self.assertEqual(page["remaining"], n - len(seen))
                cursor = page["next_offset"]
                if cursor is not None:
                    self.assertEqual(cursor, len(seen))
            self.assertEqual(records, seen)

    def test_invalid_page(self):
        records = [{"id": 1}]
        for offset in (-1, 1):
            self.assertRaises(ValueError, score_page, records, offset, 1)
        self.assertRaises(ValueError, score_page, records * 2, 0, 1)

    def test_labels(self):
        row = dict(standard_type="Ki", standard_units="nM", assay_type="B")
        validate(row, 7, 2)
        for field, value in (("standard_type", "IC50"), ("standard_type", "Kd"),
                             ("standard_units", "uM"), ("assay_type", "F"),
                             ("standard_relation", ">")):
            self.assertRaises(ValueError, validate, {**row, field: value}, 7, 2)
        self.assertRaises(ValueError, validate, {}, 7, 2)
        self.assertRaises(ValueError, validate, row, float("inf"), 2)

    def test_independence(self):
        test = {"a": ("A", 1), "b": ("B", 2)}
        for dev in ({"a": ("A", 1)}, {"c": ("B", 1)}):
            self.assertRaises(ValueError, evaluate, test, [("r", dev, test)])
        result = evaluate(test, [("r1", {}, test), ("r2", {}, {"a": ("A", 3)})])
        self.assertEqual(result[0]["paired"]["n"], 1)
        self.assertAlmostEqual(result[0]["available"]["spearman"], 1)
        self.assertEqual(result[1]["coverage"], 0.5)
        self.assertEqual(result[1]["paired"]["rmse"], 2)
        self.assertIsNone(result[1]["paired"]["spearman"])

    def test_structures(self):
        from rdkit import RDConfig
        from tempfile import TemporaryDirectory

        read = runpy.run_path(str(ROOT / "tools/check_affinity_rounds.py"))["read_table"]
        source = Path(RDConfig.RDDataDir) / "NCI/first_200.tpsa.csv"
        structures = source.read_text().splitlines()[1:4]
        probe = ROOT / ".probe"
        probe.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=probe) as folder:
            path = Path(folder) / "structures.csv"
            path.write_text("smiles,tpsa\n" + "\n".join(structures), encoding="utf-8")
            data = read(path, "")
            self.assertEqual(len(data), 3)
            self.assertRaises(ValueError, evaluate, data, [("r", data, {})])

    def test_rules(self):
        rules = ROOT / "dist/rules"
        self.assertEqual(len(list(rules.glob("*/*.md"))), 19)
        for file in rules.glob("*/*.md"):
            self.assertTrue(file.read_text(encoding="utf-8").startswith("# "), file)
        mechanism = (rules / "agents/mechanism.md").read_text(encoding="utf-8")
        self.assertIn("lig_9SL", mechanism)
        self.assertNotIn("如 `9SL`", mechanism)
        self.assertIn("next_offset", (rules / "stages/affinity_scoring.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
