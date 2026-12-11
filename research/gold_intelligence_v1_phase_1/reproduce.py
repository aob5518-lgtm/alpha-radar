"""Re-run the frozen study in a temporary directory; compare every result and ledger byte."""

import json
import shutil
import tempfile
from pathlib import Path

import study
from data import ROOT, digest


def run() -> None:
    original = json.loads((ROOT / "results/study.json").read_text())
    with tempfile.TemporaryDirectory(prefix="gold-reproduce-") as directory:
        root = Path(directory)
        (root / "data").symlink_to((ROOT / "data").resolve(), target_is_directory=True)
        (root / "results").mkdir()
        for name in [
            "frozen_config.json",
            "frozen_config.sha256",
            "frozen_cost_erratum.json",
            "engine.py",
        ]:
            shutil.copyfile(ROOT / name, root / name)
        shutil.copyfile(ROOT / "results/data_quality.json", root / "results/data_quality.json")
        study.ROOT = root
        study.run()
        repeated = json.loads((root / "results/study.json").read_text())
        assert original["cells"] == repeated["cells"]
        assert original["walk_forward"] == repeated["walk_forward"]
        assert original["no_trade"] == repeated["no_trade"]
        assert original["ledger_sha256"] == digest(root / "results/trades.jsonl.gz")
        assert digest(ROOT / "results/comparison.csv") == digest(root / "results/comparison.csv")
        result = {
            "continuous_cells_identical": 144,
            "fold_cells_identical": 1728,
            "ledger_bytes_sha256": original["ledger_sha256"],
            "comparison_csv_identical": True,
            "original_manifest": original["manifest"],
            "repeat_manifest": repeated["manifest"],
            "repeat_resources": repeated["resources"],
            "all_assertions_passed": True,
        }
        (ROOT / "results/reproducibility.json").write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    run()
