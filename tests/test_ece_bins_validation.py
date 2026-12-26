"""Regression tests for ECE bin count validation (#711)."""

import pytest

from research.analysis.statistics import analyze, scores


MISCALIBRATED_CSV = (
    "dataset,seed,sample_id,method,y_true,probability\n"
    "D,1,a,m,0,0.9\n"
    "D,1,b,m,0,0.9\n"
)


@pytest.mark.parametrize("bad_bins", [0, -1, -10, False, True, 1.5, None, "0", "10"])
def test_scores_rejects_nonpositive_or_invalid_bins(bad_bins):
    with pytest.raises(ValueError, match="ece_bins must be a positive integer"):
        scores([0, 0], [0.9, 0.9], bins=bad_bins)


@pytest.mark.parametrize("bad_bins", [0, -5, False, 2.5, None])
def test_analyze_rejects_invalid_ece_bins_and_retains_valid_ten_bin_ece(tmp_path, bad_bins):
    predictions = tmp_path / "predictions.csv"
    predictions.write_text(MISCALIBRATED_CSV, encoding="utf-8")

    with pytest.raises(ValueError, match="ece_bins must be a positive integer"):
        analyze(predictions, tmp_path / "out_bad", config={"ece_bins": bad_bins})

    result = analyze(predictions, tmp_path / "out_ok", config={"ece_bins": 10})
    assert result["per_seed"][0]["ece"] == pytest.approx(0.9)
