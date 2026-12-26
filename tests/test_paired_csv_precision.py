"""Paired estimates must preserve measured differences before rounding means."""
from decimal import Decimal
import json

import numpy as np
import pytest

from research.validation.handoff import check_contract
from research.validation.statistics import paired_csv


@pytest.mark.parametrize('offset', ['0', '9007199254740992', '-9007199254740992'])
@pytest.mark.parametrize('scale', ['1', '0.125'])
@pytest.mark.parametrize('direction', ['lower', 'higher'])
def test_paired_csv_translation_invariance(tmp_path, offset, scale, direction):
    source = tmp_path / 'scores.csv'
    offset, scale = Decimal(offset), Decimal(scale)
    # Unit means of differences, not row-weighted: [1, 3, -1] * scale.
    rows = [('a', 0, -1), ('a', 2, 1), ('b', 2, -1), ('c', 1, 2)]
    source.write_text('unit,baseline,candidate\n' + ''.join(
        f'{unit},{offset + baseline * scale},{offset + candidate * scale}\n'
        for unit, baseline, candidate in rows))
    sign = 1 if direction == 'lower' else -1
    differences = sign * float(scale) * np.array([1., 3., -1.])
    rng = np.random.default_rng(12)
    resamples = differences[rng.integers(0, 3, size=(300, 3))].mean(axis=1)
    low, high = np.quantile(resamples, [.025, .975])
    actual = paired_csv(source, unit_column='unit', baseline_column='baseline',
                        candidate_column='candidate', direction=direction,
                        bootstrap_samples=300, seed=12)
    assert actual['unit_count'] == 3
    assert actual['observation_count'] == 4
    assert actual['improvement'] == pytest.approx(differences.mean(), abs=1e-15)
    assert actual['ci_low'] == pytest.approx(low, abs=1e-15)
    assert actual['ci_high'] == pytest.approx(high, abs=1e-15)


@pytest.mark.parametrize('sampling', [False, True])
@pytest.mark.parametrize('offset', ['0', '9007199254740992', '-9007199254740992'])
@pytest.mark.parametrize('direction', ['lower', 'higher'])
def test_paired_recompute_preserves_one_count_effect(tmp_path, sampling, offset, direction):
    producer = tmp_path / 'producer'
    verifier = tmp_path / 'verifier'
    producer.mkdir()
    verifier.mkdir()
    offset = int(offset)
    (producer / 'paired.csv').write_text(
        f'unit,baseline,candidate\na,{offset + 1},{offset}\nb,{offset + 1},{offset}\n')
    expected_effect = 1.0 if direction == 'lower' else -1.0
    results = {'baseline_mean': float(offset + 1), 'candidate_mean': float(offset),
               'improvement': expected_effect, 'unit_count': 2, 'observation_count': 2}
    if sampling:
        results.update(ci_low=expected_effect, ci_high=expected_effect, confidence=.95)
    fields = {field: '/' + field for field in results}
    check = {'id': 'paired', 'kind': 'paired_recompute', 'source': 'paired.csv',
             'results': 'metrics.json', 'unit_column': 'unit',
             'baseline_column': 'baseline', 'candidate_column': 'candidate',
             'direction': direction, 'absolute_tolerance': 0, 'relative_tolerance': 0,
             'fields': fields}
    if sampling:
        check['sampling'] = {'confidence': .95, 'bootstrap_samples': 100, 'seed': 0,
                             'independent_units': True}
    contract = {'producer_node_id': 'experiment', 'checks': [check]}
    target = producer / 'metrics.json'
    target.write_text(json.dumps(results))
    accepted = check_contract(contract, producer, verifier)
    assert accepted['verification_status'] == 'accepted'
    assert accepted['checks'][0]['measured']['improvement'] == expected_effect
    # A previously rounded-to-zero result is not verified.
    results['improvement'] = 0.0
    if sampling:
        results.update(ci_low=0.0, ci_high=0.0)
    target.write_text(json.dumps(results))
    assert check_contract(contract, producer, verifier)['verification_status'] == 'rejected'


def test_paired_csv_rejects_unrepresentable_nonzero_scores(tmp_path):
    source = tmp_path / 'scores.csv'
    source.write_text('unit,baseline,candidate\na,1e-400,0\nb,1e-400,0\n')
    with pytest.raises(ValueError, match='below the supported floating-point range'):
        paired_csv(source, unit_column='unit', baseline_column='baseline',
                   candidate_column='candidate', bootstrap_samples=100)
