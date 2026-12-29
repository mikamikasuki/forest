"""Extreme finite observations must not produce nonfinite paired statistics."""
from fractions import Fraction
import json
import math

import numpy as np
import pytest

from research.validation.statistics import paired_csv


@pytest.mark.parametrize('values', [
    ('1e308', '1e308'),
    ('-1e308', '-1e308'),
    ('-1e308', '1e308'),
    ('1e308', '1e308', '-1e308'),
    ('1e308', '1e308', '-1e308', '-1e308', '1e-200'),
    ('-3', '1', '2'),
])
@pytest.mark.parametrize('direction', ['higher', 'lower'])
def test_extreme_paired_bootstrap_is_finite(tmp_path, values, direction):
    source = tmp_path / 'scores.csv'
    target = tmp_path / 'statistics.json'
    source.write_text('id,A,B\n' + ''.join(
        f'u{i},0,{value}\n' for i, value in enumerate(values)))
    scores = [Fraction(float(value)) for value in values]
    effects = scores if direction == 'higher' else [-value for value in scores]

    # Independent exact arithmetic oracle using the actual deterministic draws.
    rng = np.random.default_rng(12)
    indices = rng.integers(0, len(values), size=(100, len(values)))
    draws = sorted(sum(effects[i] for i in row) / len(values) for row in indices)
    alpha = (1 - .95) / 2

    def quantile(q):
        rank = Fraction((len(draws) - 1) * q)
        lower = math.floor(rank)
        weight = rank - lower
        return float(draws[lower] * (1 - weight) + draws[lower + 1] * weight)

    expected = {'baseline_mean': 0.,
                'candidate_mean': float(sum(scores) / len(scores)),
                'improvement': float(sum(effects) / len(effects)),
                'ci_low': quantile(alpha), 'ci_high': quantile(1 - alpha)}
    actual = paired_csv(source, unit_column='id', baseline_column='A',
                        candidate_column='B', direction=direction,
                        bootstrap_samples=100, seed=12, output=target)
    assert actual['status'] == 'ANALYZED'
    for name, value in expected.items():
        assert math.isfinite(actual[name]), name
        assert actual[name] == pytest.approx(value, rel=2e-15, abs=0), name

    def reject_constant(token):
        pytest.fail(f'Nonstandard JSON constant: {token}')

    assert json.loads(target.read_text(), parse_constant=reject_constant) == actual


def test_paired_csv_rejects_unrepresentable_difference(tmp_path):
    source = tmp_path / 'scores.csv'
    target = tmp_path / 'statistics.json'
    source.write_text('id,A,B\nu1,-1e308,1e308\nu2,0,1\n')
    with pytest.raises(ValueError, match='floating-point range'):
        paired_csv(source, unit_column='id', baseline_column='A',
                   candidate_column='B', direction='higher',
                   bootstrap_samples=100, output=target)
    assert not target.exists()


@pytest.mark.parametrize('direction', ['higher', 'lower'])
def test_extreme_repeated_unit_means_and_absolute_means(tmp_path, direction):
    source = tmp_path / 'scores.csv'
    # Two independent units, uneven row counts. Both absolute means have
    # unrepresentable intermediate sums but finite, exactly known values.
    source.write_text('id,A,B\nu1,1e308,8e307\nu1,1e308,8e307\nu2,1e308,8e307\n')
    actual = paired_csv(source, unit_column='id', baseline_column='A',
                        candidate_column='B', direction=direction,
                        bootstrap_samples=100)
    effect = 2e307 * (1 if direction == 'lower' else -1)
    assert actual['unit_count'] == 2 and actual['observation_count'] == 3
    assert actual['baseline_mean'] == pytest.approx(1e308)
    assert actual['candidate_mean'] == pytest.approx(8e307)
    for name in ('improvement', 'ci_low', 'ci_high'):
        assert actual[name] == pytest.approx(effect, rel=1e-15, abs=0)
