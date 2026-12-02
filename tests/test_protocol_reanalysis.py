import json

import pandas as pd
import pytest

from research.analysis.statistics import analyze


def _predictions():
    rows = []
    for seed in (7, 19):
        for sample_id, label, prior, balanced in (
            (10, 0, 0.10, 0.30),
            (11, 0, 0.20, 0.40),
            (12, 0, 0.95, 0.05),
        ):
            rows.append({"dataset": "adult", "seed": seed, "sample_id": sample_id, "method": "prior_corrected", "y_true": label, "probability": prior})
            rows.append({"dataset": "adult", "seed": seed, "sample_id": sample_id, "method": "balanced_raw", "y_true": label, "probability": balanced})
    return pd.DataFrame(rows)


def _run(tmp_path, frame, test_n=3):
    source = tmp_path / "run"
    source.mkdir()
    (source / "config.json").write_text(json.dumps({
        "protocol_version": 2,
        "datasets": ["adult"],
        "seeds": [7, 19],
        "candidate": "prior_corrected",
        "primary_baseline": "balanced_raw",
        "comparison_baselines": ["balanced_raw"],
        "bootstrap_samples": 100,
    }))
    (source / "training.json").write_text(json.dumps([
        {"dataset": "adult", "seed": seed, "protocol_version": 2, "test_n": test_n,
         "fit_seconds": {"prior_corrected": 1.0, "balanced_raw": 1.0}}
        for seed in (7, 19)
    ]))
    frame.to_csv(source / "predictions.csv", index=False)
    return source / "predictions.csv"


def test_protocol_two_reanalysis_accepts_complete_receipt(tmp_path):
    result = analyze(_run(tmp_path, _predictions()), tmp_path / "out")
    assert result["status"] == "ANALYZED"
    assert result["evidence_label"] == "MEASURED"
    comparison = result["comparisons"][0]
    assert comparison["unique_test_objects"] == 3
    assert comparison["difference"] == pytest.approx(0.23333333)


def test_protocol_two_reanalysis_rejects_truncated_holdout(tmp_path):
    frame = _predictions()
    frame = frame[frame.sample_id != 12]
    with pytest.raises(ValueError, match=r"cardinality .* expected 3, observed 2"):
        analyze(_run(tmp_path, frame), tmp_path / "out")
    assert not (tmp_path / "out" / "metrics.json").exists()


def test_protocol_two_reanalysis_rejects_relabelled_holdout(tmp_path):
    frame = _predictions()
    frame.loc[(frame.seed == 19) & (frame.sample_id == 12), "y_true"] = 1
    with pytest.raises(ValueError, match="consistent test labels across seeds"):
        analyze(_run(tmp_path, frame), tmp_path / "out")


def test_protocol_two_reanalysis_rejects_changed_test_ids_across_seeds(tmp_path):
    frame = _predictions()
    frame.loc[(frame.seed == 19) & (frame.sample_id == 12), "sample_id"] = 13
    with pytest.raises(ValueError, match="one unchanged test set across seeds"):
        analyze(_run(tmp_path, frame), tmp_path / "out")


def test_protocol_two_reanalysis_requires_test_cardinality_receipt(tmp_path):
    frame = _predictions()
    path = _run(tmp_path, frame)
    manifest = json.loads((path.parent / "training.json").read_text())
    for row in manifest:
        del row["test_n"]
    (path.parent / "training.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="test cardinality receipt"):
        analyze(path, tmp_path / "out")


@pytest.mark.parametrize("override", [{"protocol_version": 1}, {"protocol_version": None}, {"protocol_version": "2"}])
def test_protocol_two_checks_survive_protocol_version_override(tmp_path, override):
    frame = _predictions()
    frame = frame[frame.sample_id != 12]
    with pytest.raises(ValueError, match=r"cardinality .* expected 3, observed 2"):
        analyze(_run(tmp_path, frame), tmp_path / "out", override)
    assert not (tmp_path / "out" / "metrics.json").exists()
