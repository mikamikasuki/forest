"""Computed mean intervals must retain an actual sampling-unit count."""
from copy import deepcopy

import pytest

from research.analysis.presentation import build_statistical_results
from tests.test_statistical_results import explicit, observations, publication_analysis


def _analysis(unit):
    rows = observations([2, 5, 11])
    if unit == 'unit_id':
        rows = observations([2, 5, 11], unit_id='a') + observations([1, 4, 7], unit_id='b')
    return publication_analysis([explicit(rows, uncertainty={
        'type': 't_ci', 'unit': unit, 'independent': True})])


def _record(analysis):
    return analysis['metrics']['statistical_results']['records'][0]


@pytest.mark.parametrize('unit, retained', [
    ('seed', {}), ('seed', {'n_observations': 3}),
    ('seed', {'n_pairs': 3}), ('unit_id', {}),
    ('unit_id', {'n_seeds': 3, 'n_observations': 6}),
    ('unit_id', {'n_seeds': 3, 'n_pairs': 2}),
])
@pytest.mark.parametrize('missing_as_null', [False, True])
def test_computed_mean_interval_requires_sampling_count(unit, retained, missing_as_null):
    analysis = _analysis(unit)
    row = _record(analysis)
    for name in ('n_units', 'n_seeds', 'n_observations'):
        if missing_as_null:
            row[name] = None
        else:
            row.pop(name)
    row.update(retained)
    before = deepcopy(analysis)
    with pytest.raises(ValueError, match='Mean t intervals require a count'):
        build_statistical_results([analysis])
    assert analysis == before


@pytest.mark.parametrize('unit, retained', [
    ('seed', {'n_units': 3}), ('seed', {'n_seeds': 3}),
    ('unit_id', {'n_units': 2}),
])
def test_valid_partial_count_retains_mean_interval(unit, retained):
    analysis = _analysis(unit)
    row = _record(analysis)
    interval = row['ci_low'], row['ci_high']
    for name in ('n_units', 'n_seeds', 'n_observations'):
        row.pop(name)
    row.update(retained)
    actual = build_statistical_results([analysis])['records'][0]
    assert (actual['ci_low'], actual['ci_high']) == interval
    assert all(actual[name] == value for name, value in retained.items())


@pytest.mark.parametrize('reverse', [False, True])
def test_complementary_record_can_supply_sampling_count(reverse):
    interval_source = _analysis('seed')
    row = _record(interval_source)
    interval = row['ci_low'], row['ci_high']
    for name in ('n_units', 'n_seeds', 'n_observations'):
        row.pop(name)
    count_source = publication_analysis([explicit(observations([2, 5, 11]))])
    count_source['id'] = 'descriptive'
    runs = [interval_source, count_source]
    actual = build_statistical_results(runs[::-1] if reverse else runs)['records'][0]
    assert actual['n_units'] == actual['n_seeds'] == 3
    assert (actual['ci_low'], actual['ci_high']) == interval


def test_reported_interval_and_descriptive_summary_may_lack_count():
    reported = _analysis('seed')
    row = _record(reported)
    interval = row['ci_low'], row['ci_high']
    row['uncertainty']['type'] = 'reported_ci'
    for name in ('n_units', 'n_seeds', 'n_observations'):
        row.pop(name)
    actual = build_statistical_results([reported])['records'][0]
    assert (actual['ci_low'], actual['ci_high']) == interval
    descriptive = publication_analysis([explicit(observations([2, 5, 11]))])
    for name in ('n_units', 'n_seeds', 'n_observations'):
        _record(descriptive).pop(name)
    actual = build_statistical_results([descriptive])['records'][0]
    assert actual['sd'] is not None and actual['n_units'] is None
