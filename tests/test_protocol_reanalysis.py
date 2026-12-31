import json

import pandas as pd
import pytest

from research.analysis.statistics import analyze, verify_reproduction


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


@pytest.mark.parametrize("reverse", [False, True])
def test_protocol_two_reanalysis_rejects_conflicting_training_receipts(tmp_path, reverse):
    frame = _predictions()
    frame = frame[frame.sample_id != 12]
    path = _run(tmp_path, frame)
    manifest_path = path.parent / "training.json"
    originals = json.loads(manifest_path.read_text())
    conflicting = [{**row, "test_n": 2} for row in originals]
    manifest = conflicting + originals if reverse else originals + conflicting
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match=r"Duplicate training manifest receipt for adult/7"):
        analyze(path, tmp_path / "out")
    assert not (tmp_path / "out" / "metrics.json").exists()


def test_protocol_two_reanalysis_rejects_identical_training_receipts(tmp_path):
    path = _run(tmp_path, _predictions())
    manifest_path = path.parent / "training.json"
    manifest = json.loads(manifest_path.read_text())
    manifest.append(manifest[0])
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match=r"Duplicate training manifest receipt for adult/7"):
        analyze(path, tmp_path / "out")
    assert not (tmp_path / "out" / "metrics.json").exists()


@pytest.mark.parametrize("extra", [{"dataset": "bank"}, {"seed": 23}])
def test_protocol_two_reanalysis_rejects_unexpected_training_receipts(tmp_path, extra):
    path = _run(tmp_path, _predictions())
    manifest_path = path.parent / "training.json"
    manifest = json.loads(manifest_path.read_text())
    manifest.append({**manifest[0], **extra})
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="Unexpected Protocol 2 training manifest receipts"):
        analyze(path, tmp_path / "out")
    assert not (tmp_path / "out" / "metrics.json").exists()


def test_protocol_two_reanalysis_rejects_missing_training_receipt(tmp_path):
    path = _run(tmp_path, _predictions())
    manifest_path = path.parent / "training.json"
    manifest = json.loads(manifest_path.read_text())
    manifest_path.write_text(json.dumps(manifest[:1]))
    with pytest.raises(ValueError, match="complete training manifest"):
        analyze(path, tmp_path / "out")


def test_protocol_two_reanalysis_is_invariant_to_receipt_order(tmp_path):
    path = _run(tmp_path, _predictions())
    first = analyze(path, tmp_path / "first")
    manifest_path = path.parent / "training.json"
    manifest = json.loads(manifest_path.read_text())
    manifest_path.write_text(json.dumps(list(reversed(manifest))))
    second = analyze(path, tmp_path / "second")
    assert first == second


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


def test_protocol_two_reanalysis_override_cannot_omit_configured_seed(tmp_path):
    frame = _predictions()
    frame = frame[frame.seed != 19]
    with pytest.raises(ValueError, match=r"Incomplete configured dataset/seed grid: missing=\[\(\'adult\', 19\)\]"):
        analyze(_run(tmp_path, frame), tmp_path / "out", {"seeds": [7]})
    assert not (tmp_path / "out" / "metrics.json").exists()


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


def _write_predictions(directory, ids_by_method):
    directory.mkdir()
    path = directory / "predictions.csv"
    lines = ["dataset,seed,sample_id,method,y_true,probability"]
    for method, ids in ids_by_method.items():
        for index, sample_id in enumerate(ids):
            label = index % 2
            offset = 0.1 + 0.05 * index if method == "prior_corrected" else 0.4
            lines.append(f"D,1,{sample_id},{method},{label},{abs(label - offset)}")
    path.write_text("\n".join(lines) + "\n")
    return path


ANALYSIS = {"bootstrap_samples": 100, "comparison_baselines": ["balanced_raw"]}


def test_analysis_rejects_methods_with_different_textual_sample_ids(tmp_path):
    path = _write_predictions(tmp_path / "run", {"balanced_raw": ["001", "002"], "prior_corrected": ["1", "2"]})
    with pytest.raises(ValueError, match="Incomplete observation grid"):
        analyze(path, tmp_path / "analysis", ANALYSIS)


@pytest.mark.parametrize("ids", [["1", "01", "NA", "x"], ["x", " x "]])
def test_analysis_keeps_ids_that_differ_only_in_their_spelling(tmp_path, ids):
    path = _write_predictions(tmp_path / "run", {"balanced_raw": ids, "prior_corrected": ids})
    result = analyze(path, tmp_path / "analysis", ANALYSIS)
    assert result["comparisons"][0]["unique_test_objects"] == len(ids)


def test_analysis_rejects_missing_explicit_candidate(tmp_path):
    path = _run(tmp_path, _predictions())
    with pytest.raises(ValueError, match="not_evaluated"):
        analyze(path, tmp_path / "out", {"candidate": "not_evaluated"})
    assert not (tmp_path / "out" / "metrics.json").exists()


def test_analysis_rejects_missing_explicit_primary_baseline(tmp_path):
    path = _run(tmp_path, _predictions())
    with pytest.raises(ValueError, match="missing_baseline"):
        analyze(path, tmp_path / "out", {"primary_baseline": "missing_baseline"})
    assert not (tmp_path / "out" / "metrics.json").exists()


@pytest.mark.parametrize("ids", [["1", ""], ["1", " \t"], [" ", "  "]])
def test_analysis_rejects_a_blank_sample_id(tmp_path, ids):
    path = _write_predictions(tmp_path / "run", {"balanced_raw": ids, "prior_corrected": ids})
    with pytest.raises(ValueError, match="missing sample_id"):
        analyze(path, tmp_path / "analysis", ANALYSIS)
    assert not (tmp_path / "analysis" / "metrics.json").exists()


def test_interval_does_not_depend_on_the_padding_of_numeric_ids(tmp_path):
    intervals = []
    for name, ids in (("plain", [str(i) for i in range(1, 13)]), ("padded", [f"{i:02}" for i in range(1, 13)])):
        path = _write_predictions(tmp_path / name, {"balanced_raw": ids, "prior_corrected": ids})
        comparison = analyze(path, tmp_path / f"{name}_analysis", ANALYSIS)["comparisons"][0]
        intervals.append((comparison["ci_low"], comparison["ci_high"]))
    assert intervals[0] == intervals[1]


@pytest.mark.parametrize("repeated, status", [("001", "VERIFIED"), ("1", "MISMATCH")])
def test_reproduction_compares_exact_sample_ids(tmp_path, repeated, status):
    _write_predictions(tmp_path / "first", {"balanced_raw": ["001"]})
    _write_predictions(tmp_path / "second", {"balanced_raw": [repeated]})
    result = verify_reproduction(tmp_path / "first", tmp_path / "second")
    assert result["status"] == status
    assert result["exact_predictions"] is (status == "VERIFIED")


@pytest.mark.parametrize("header", ["probability", '"probability"'])
def test_reanalysis_rejects_conflicting_duplicate_probability_headers(tmp_path, header):
    frame = _predictions()
    conflicting = frame.method.map({"prior_corrected": 0.01, "balanced_raw": 0.99})
    path = _run(tmp_path, frame)
    frame.insert(len(frame.columns), "second_probability", conflicting)
    csv_text = frame.to_csv(index=False).replace("second_probability", header, 1)
    path.write_text(csv_text, encoding="utf-8-sig")
    with pytest.raises(ValueError, match=r"Duplicate prediction column names: .*probability"):
        analyze(path, tmp_path / "out")
    assert not (tmp_path / "out" / "metrics.json").exists()


@pytest.mark.parametrize("ambiguous_run", ["first", "second"])
def test_reproduction_rejects_duplicate_probability_in_either_run(tmp_path, ambiguous_run):
    for run in ("first", "second"):
        path = _write_predictions(tmp_path / run, {"balanced_raw": ["001", "1"]})
        if run == ambiguous_run:
            lines = path.read_text().splitlines()
            lines[0] += ",probability"
            path.write_text("\n".join([lines[0], *(line + ",0.99" for line in lines[1:])]) + "\n")
    with pytest.raises(ValueError, match=r"Duplicate prediction column names: .*probability"):
        verify_reproduction(tmp_path / "first", tmp_path / "second")


def test_reanalysis_rejects_duplicate_literal_na_headers(tmp_path):
    frame = _predictions()
    frame.insert(len(frame.columns), "NA", "first")
    frame.insert(len(frame.columns), "NA", "second", allow_duplicates=True)
    path = _run(tmp_path, frame)
    with pytest.raises(ValueError, match=r"Duplicate prediction column names: .*NA"):
        analyze(path, tmp_path / "out")


def test_reanalysis_accepts_distinct_extra_column_names(tmp_path):
    frame = _predictions()
    frame["probability.1"] = 0.99
    frame["Probability"] = 0.01
    result = analyze(_run(tmp_path, frame), tmp_path / "out")
    assert result["comparisons"][0]["difference"] == pytest.approx(0.23333333)
