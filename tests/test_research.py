"""Numerical contracts and actual artifact rendering, no network dependency."""
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from scipy.special import expit, logit

from research.analysis.statistics import analyze, paired_comparison, scores
from research.experiments.case import configuration, split_indices
from research.figures.render import render_figure, revise_style
from research.literature.sources import bibtex, import_bibliography
from research.paper.manuscript import check_paper, compile_paper


def test_prior_correction_inverts_population_weighting():
    natural = np.linspace(0.0001, 0.9999, 300)
    for prevalence in [0.03, 0.12, 0.25, 0.5]:
        ratio = (1 - prevalence) / prevalence
        balanced = ratio * natural / (ratio * natural + 1 - natural)
        restored = expit(logit(balanced) + logit(prevalence))
        np.testing.assert_allclose(restored, natural, atol=1e-13)
        assert np.array_equal(np.argsort(balanced), np.argsort(restored))


def test_scores_independent_formula_and_extreme_probabilities():
    result = scores([0, 1, 1, 0], [0, 1, 0.5, 0.5])
    assert result["brier"] == 0.125
    assert result["log_loss"] == pytest.approx(np.log(2) / 2)
    assert result["auc"] == 0.875
    with pytest.raises(ValueError):
        scores([0, 1], [0.2, float("nan")])
    with pytest.raises(ValueError):
        scores([0, 2], [0.2, 0.8])


def _predictions():
    rows = []
    for seed in [1, 2]:
        for index in range(40):
            y = index % 2
            for method, p in [("baseline", 0.5), ("candidate", 0.8 if y else 0.2)]:
                rows.append({"dataset": "test_fixture", "seed": seed, "sample_id": index, "method": method, "y_true": y, "probability": p})
    return pd.DataFrame(rows)


def test_pairing_clusters_repeated_identity_and_detects_missing_rows():
    frame = _predictions()
    result = paired_comparison(frame, "candidate", "baseline", samples=100)
    assert result["unique_test_objects"] == 40
    assert result["paired_predictions"] == 80
    assert result["difference"] == pytest.approx(-0.21)
    assert result["ci_high"] == pytest.approx(-0.21)
    with pytest.raises(ValueError, match="identical paired"):
        paired_comparison(frame.iloc[1:], "candidate", "baseline", samples=100)


@pytest.mark.parametrize("missing_id", [np.nan, "", " \t"])
def test_paired_comparison_rejects_missing_object_identity(missing_id):
    frame = _predictions().query('sample_id in [1, 2, 3]').copy()
    frame["sample_id"] = frame.sample_id.replace(1, missing_id)
    with pytest.raises(ValueError, match="missing sample_id"):
        paired_comparison(frame, "candidate", "baseline", samples=100)


def test_reanalysis_with_one_object_preserves_effect_without_inference(tmp_path):
    frame = _predictions().query('sample_id == 1')
    source = tmp_path / "predictions.csv"
    frame.to_csv(source, index=False)
    result = analyze(source, tmp_path, {
        "candidate": "candidate", "comparison_baselines": ["baseline"],
        "bootstrap_samples": 100,
    })
    row = result["comparisons"][0]
    assert row["unique_test_objects"] == 1
    assert row["paired_predictions"] == 2
    assert row["difference"] == pytest.approx(-0.21)
    assert row["seed_differences"] == pytest.approx({"1": -0.21, "2": -0.21})
    assert row["bootstrap_samples"] == 0

    no_inference = ["ci_low", "ci_high", "confidence", "p_bootstrap", "p_holm"]
    json_row = json.loads((tmp_path / "metrics.json").read_text())["comparisons"][0]
    assert all(row[field] is json_row[field] is None for field in no_inference)
    assert pd.read_csv(tmp_path / "comparisons.csv")[no_inference].isna().all().all()


def test_reanalysis_skewed_mean_zero_null_retains_percentiles_without_p_values(tmp_path):
    # A realized sample of 50 from a mean-zero population with probabilities
    # 0.3 at -0.9 and 0.7 at 27/70. The old tail is 0.015 for this sample.
    differences = np.repeat([-0.9, 27 / 70], [8, 42])
    frame = pd.DataFrame({
        "dataset": "fixture", "seed": 1, "sample_id": np.tile(np.arange(50), 2),
        "method": np.repeat(["baseline", "candidate"], 50), "y_true": 0,
        "probability": np.sqrt(np.r_[np.maximum(-differences, 0), np.maximum(differences, 0)]),
    })
    source = tmp_path / "predictions.csv"
    frame.to_csv(source, index=False)
    result = analyze(source, tmp_path, {
        "candidate": "candidate", "comparison_baselines": ["baseline"],
        "bootstrap_samples": 399, "bootstrap_seed": 42,
    })
    row = result["comparisons"][0]
    assert row["unique_test_objects"] == 50
    assert row["difference"] == pytest.approx(0.18)
    assert 0 < row["ci_low"] < row["difference"] < row["ci_high"]
    assert row["confidence"] == 0.95 and row["bootstrap_samples"] == 399

    json_row = json.loads((tmp_path / "metrics.json").read_text())["comparisons"][0]
    assert all(row[field] is json_row[field] is None for field in ["p_bootstrap", "p_holm"])
    assert pd.read_csv(tmp_path / "comparisons.csv")[["p_bootstrap", "p_holm"]].isna().all().all()


def test_case_manuscript_leaves_legacy_single_object_inference_unbound(tmp_path):
    from examples.class_weight_paper import generate_example_paper

    run = tmp_path / "run"
    run.mkdir()
    config = configuration({"datasets": ["adult"], "seeds": [1], "bootstrap_samples": 100})
    probabilities = {
        "balanced_raw": .5, "prior_corrected": .9, "sigmoid": .85,
        "intercept_only": .7, "unweighted_lr": .8, "hgb": .6,
    }
    source = run / "predictions.csv"
    pd.DataFrame([
        {"dataset": "adult", "seed": 1, "sample_id": "only", "method": method,
         "y_true": 1, "probability": probability}
        for method, probability in probabilities.items()
    ]).to_csv(source, index=False)
    files = {
        "config.json": config,
        "training.json": [{"dataset": "adult", "seed": 1, "test_n": 1, "fit_seconds": dict.fromkeys(probabilities, 0.1)}],
        "datasets.json": {"adult": {"rows": 1, "features": 1, "prevalence": 1, "exact_duplicates_removed": 0}},
        "environment.json": {"python": "fixture", "scikit_learn": "fixture"},
        "design.json": {},
    }
    for filename, payload in files.items():
        (run / filename).write_text(json.dumps(payload))
    metrics = analyze(source, run)
    for row in metrics["comparisons"]:
        row.update(ci_low=row["difference"], ci_high=row["difference"], confidence=.95,
                   p_bootstrap=.001, p_holm=.005)
    historical_metrics = json.dumps(metrics)
    (run / "metrics.json").write_text(historical_metrics)

    paper = tmp_path / "paper"
    generated = generate_example_paper(run, paper)
    assert (paper / "metrics.json").read_text() == historical_metrics
    bindings = [entry["pointer"] for entry in generated["bindings"]]
    assert "/comparisons/0/difference" in bindings
    assert all(not pointer.endswith(("/ci_low", "/ci_high", "/p_holm", "/p_bootstrap")) for pointer in bindings)
    assert "interval unavailable" in (paper / "paper.tex").read_text()

    header, *rows = source.read_text().splitlines()
    source.write_text(header + ",probability\n" + "".join(row + ",0.1\n" for row in rows))
    with pytest.raises(ValueError, match="Duplicate.*probability"):
        generate_example_paper(run, tmp_path / "ambiguous")


def test_reanalysis_from_predictions_reacts_to_actual_data(tmp_path):
    frame = _predictions()
    source = tmp_path / "predictions.csv"
    frame.to_csv(source, index=False)
    config = {"candidate": "candidate", "primary_baseline": "baseline", "comparison_baselines": ["baseline"], "bootstrap_samples": 100}
    first = analyze(source, tmp_path, config)
    assert first["comparisons"][0]["difference"] == pytest.approx(-0.21)
    frame.loc[frame.method == "candidate", "probability"] = 0.5
    frame.to_csv(source, index=False)
    second = analyze(source, tmp_path, config)
    assert second["comparisons"][0]["difference"] == 0
    assert json.loads((tmp_path / "metrics.json").read_text())["prediction_rows"] == 160


def test_invalid_experiment_configuration():
    with pytest.raises(ValueError):
        configuration({"train_fraction": 0.9, "calibration_fraction": 0.2})
    with pytest.raises(ValueError):
        configuration({"seeds": [7, 7]})


def test_protocol_two_test_set_is_untouched_across_repetitions():
    y = np.tile([0, 0, 0, 1], 250)
    config = configuration()
    splits = [split_indices(y, seed, config) for seed in config["seeds"]]
    fixed_test = set(splits[0]["test"])
    for split in splits:
        train, calibration = set(split["train"]), set(split["calibration"])
        assert set(split["test"]) == fixed_test
        assert not train & calibration
        assert not fixed_test & (train | calibration)
        assert train == set(split["tuning_train"]) | set(split["tuning_validation"])
        assert not set(split["tuning_train"]) & set(split["tuning_validation"])
        assert len(train | calibration | fixed_test) == len(y)


@pytest.mark.parametrize("missing", ["seed", "method", "observation"])
def test_analysis_rejects_missing_declared_experimental_grid(tmp_path, missing):
    frame = _predictions()
    if missing == "seed":
        frame = frame[frame.seed != 2]
    elif missing == "method":
        frame = frame[frame.method != "baseline"]
    else:
        frame = frame.drop(frame.index[-1])
    path = tmp_path / "predictions.csv"
    frame.to_csv(path, index=False)
    with pytest.raises(ValueError, match="[Ii]ncomplete"):
        analyze(path, tmp_path, {"datasets": ["test_fixture"], "seeds": [1, 2], "expected_methods": ["baseline", "candidate"], "bootstrap_samples": 100})


def test_real_figure_exports_and_style_changes(tmp_path):
    rows = [{"dataset": "observed_fixture", "method": "prior_corrected", "brier": 0.04, "brier_std": 0.001}]
    result = render_figure(tmp_path, rows, {"title": "Numerical test fixture"})
    assert Path(result["pdf"]).read_bytes().startswith(b"%PDF")
    assert Path(result["png"]).read_bytes().startswith(b"\x89PNG")
    original = Path(result["svg"]).read_text()
    changed = revise_style("color #112233 font size 13 width 10")
    render_figure(tmp_path, rows, changed)
    assert Path(result["svg"]).read_text() != original
    assert "#112233" in Path(result["svg"]).read_text()
    assert (tmp_path / "plot.py").is_file()


def test_manuscript_checker_finds_missing_and_stale_bindings(tmp_path):
    (tmp_path / "paper.tex").write_text(r"\cite{absent} \includegraphics{absent.pdf} TODO")
    (tmp_path / "references.bib").write_text("@article{present,title={Example}}")
    (tmp_path / "metrics.json").write_text('{"score": 0.2}')
    (tmp_path / "bindings.json").write_text('[{"macro":"Result", "file":"metrics.json","pointer":"/score", "value":0.1}]')
    codes = {issue["code"] for issue in check_paper(tmp_path)["issues"]}
    assert codes == {"missing_citation", "missing_figure", "placeholder", "stale_metric"}


@pytest.mark.parametrize("citation", [
    r"\citep[p.~3]{present,absent}", r"\citep[see][p.~3]{present, absent}", r"\citep[see][]{absent}",
    r"\citet*{absent}", r"\citealp*[e.g.,][]{absent}", "\\citep[see]\n[p.~3]{absent}",
])
def test_manuscript_checker_reads_citations_with_notes_and_stars(tmp_path, citation):
    (tmp_path / "references.bib").write_text("@article{present,title={Example}}")
    (tmp_path / "paper.tex").write_text(citation)
    assert check_paper(tmp_path)["issues"] == [{"code": "missing_citation", "message": "absent"}]
    (tmp_path / "paper.tex").write_text(citation.replace("absent", "present"))
    assert check_paper(tmp_path)["issues"] == []


def test_bibliography_nested_braces_and_ris():
    imported = import_bibliography('@article{k, title={A {nested} title}, author={Smith, Jane}, year={2024}}')
    assert imported[0]["citation_key"] == "k"
    assert "nested" in imported[0]["title"]
    ris = import_bibliography("TY  - JOUR\nTI  - Real metadata\nAU  - Smith, Jane\nER  -", "ris")
    assert ris[0]["title"] == "Real metadata"
    assert "@article" in bibtex(ris)


def test_compile_rejects_path_outside_paper(tmp_path):
    with pytest.raises(ValueError):
        compile_paper(tmp_path, "../outside.tex")
