"""Scientific invariants for the statistical evidence contract."""
from copy import deepcopy
import math

import numpy as np
import pytest
from scipy import stats

from research.analysis.presentation import attach_statistical_evidence, build_statistical_results
from research.paper.evidence import _numbers, resolve_pointer


@pytest.mark.parametrize('token', ['-1', '-0', '+1', '01', ' 1', '1 ', '１', '0_1'])
def test_metric_pointer_requires_canonical_array_indices(token):
    with pytest.raises(ValueError):
        resolve_pointer({'values': [10, 20]}, f'/values/{token}')
    assert resolve_pointer({token: [10, 20]}, f'/{token}/1') == 20


def explicit(rows, *, run_id='r', **options):
    return {'id': run_id, 'metrics': {'statistics': {
        'observations': rows, 'metrics': {'score': {'direction': 'higher', 'unit': '%', 'precision': 2}},
        **options}}}


def observations(values, *, dataset='D', method='A', **fields):
    return [{'dataset': dataset, 'method': method, 'metric': 'score', 'value': value,
             'seed': seed, **fields} for seed, value in enumerate(values)]


def bundle(runs):
    result = {'runs': deepcopy(runs), 'metrics': []}
    for run in runs:
        for pointer, value in _numbers(run['metrics']):
            result['metrics'].append({'id': 'm' + str(len(result['metrics'])), 'run_id': run['id'],
                                      'pointer': pointer, 'value': value})
    return result


def test_merge_all_runs_retains_actual_repetitions():
    runs = [explicit(observations([10, 14]), run_id='first'),
            explicit([{**observations([18])[0], 'seed': 2}], run_id='second')]
    result = build_statistical_results(runs)
    row = result['records'][0]
    assert row['estimate'] == 14
    assert row['sd'] == 4
    assert row['n_units'] == row['n_seeds'] == 3
    assert {location['run_id'] for location in row['source_locations']} == {'first', 'second'}
    assert row['se'] is None and row['ci_low'] is None


def test_single_unit_never_has_fake_zero_uncertainty():
    row = build_statistical_results([explicit(observations([12]))])['records'][0]
    assert row['sd'] is row['se'] is row['ci_low'] is row['ci_high'] is None
    assert row['uncertainty']['type'] == 'none'


def test_conflicting_identity_is_rejected_even_with_dedup_policy():
    runs = [explicit(observations([1]), duplicate_policy='merge_identical'),
            explicit(observations([2]), run_id='other', duplicate_policy='merge_identical')]
    with pytest.raises(ValueError, match='Conflicting observation identity'):
        build_statistical_results(runs)


def test_explicit_equal_duplicate_requires_policy_then_preserves_sources():
    runs = [explicit(observations([1])), explicit(observations([1]), run_id='other')]
    with pytest.raises(ValueError, match='Duplicate observation identity'):
        build_statistical_results(runs)
    for run in runs:
        run['metrics']['statistics']['duplicate_policy'] = 'merge_identical'
    result = build_statistical_results(runs)
    assert result['records'][0]['n_units'] == 1
    assert len(result['records'][0]['source_locations']) == 2
    assert result['deduplications'][0]['policy'].startswith('Exact identity')


def test_legacy_exact_reanalysis_is_traceably_deduplicated():
    metric = {'per_seed': [{'dataset': 'D', 'method': 'A', 'seed': 0, 'accuracy': .8},
                           {'dataset': 'D', 'method': 'A', 'seed': 1, 'accuracy': .9}],
              'summary': [{'dataset': 'D', 'method': 'A', 'seeds': 2,
                           'accuracy': .85, 'accuracy_std': math.sqrt(.005)}]}
    result = build_statistical_results([{'id': 'experiment', 'metrics': metric},
                                        {'id': 'reanalysis', 'metrics': deepcopy(metric)}])
    assert len(result['records']) == 1
    assert result['records'][0]['n_units'] == 2
    assert len(result['deduplications']) == 2
    assert len(result['records'][0]['source_locations']) == 4


@pytest.mark.parametrize('kind', ['se', 't_ci', 'bootstrap'])
def test_inference_requires_independence_declaration(kind):
    with pytest.raises(ValueError, match='independent:true'):
        build_statistical_results([explicit(observations([1, 2, 3]), uncertainty={'type': kind})])


def test_t_interval_matches_actual_units_and_t_quantile():
    values = [3, 5, 9, 11]
    result = build_statistical_results([explicit(observations(values),
        uncertainty={'type': 't_ci', 'unit': 'seed', 'independent': True, 'confidence': .95})])
    row = result['records'][0]
    expected_se = np.std(values, ddof=1) / 2
    half = stats.t.ppf(.975, 3) * expected_se
    assert row['estimate'] == 7
    assert row['se'] == pytest.approx(expected_se)
    assert row['ci_low'] == pytest.approx(7 - half)
    assert row['ci_high'] == pytest.approx(7 + half)


def test_bootstrap_is_deterministic_and_bounded_by_actual_values():
    run = explicit(observations([1, 4, 7, 10]), uncertainty={
        'type': 'bootstrap', 'unit': 'seed', 'independent': True, 'seed': 42, 'samples': 500})
    first = build_statistical_results([run])['records'][0]
    second = build_statistical_results([run])['records'][0]
    assert first == second
    assert 1 <= first['ci_low'] <= first['estimate'] <= first['ci_high'] <= 10


def test_repeated_objects_are_reduced_before_uncertainty():
    rows = [{'dataset': 'D', 'method': 'A', 'metric': 'score', 'unit_id': person,
             'seed': seed, 'value': value} for seed in range(5)
            for person, value in [('p1', 1), ('p2', 9)]]
    row = build_statistical_results([explicit(rows, uncertainty={'type': 't_ci', 'unit': 'unit_id',
        'independent': True})])['records'][0]
    assert row['n_units'] == 2
    assert row['n_observations'] == 10 and row['n_seeds'] == 5
    assert row['sampling_unit'] == 'unit_id'
    assert row['se'] == pytest.approx(4)
    assert 'conditional on supplied seeds' in row['uncertainty']['scope']


def test_object_rows_require_an_explicit_sampling_unit():
    rows = [{'dataset': 'D', 'method': 'A', 'metric': 'score', 'unit_id': 'p1', 'value': 4}]
    with pytest.raises(ValueError, match='explicit uncertainty.unit'):
        build_statistical_results([explicit(rows)])


def test_unit_weighting_is_equal_not_accidental_row_weighting():
    rows = [{'dataset': 'D', 'method': 'A', 'metric': 'score', 'unit_id': 'p1', 'seed': 0, 'value': 0},
            {'dataset': 'D', 'method': 'A', 'metric': 'score', 'unit_id': 'p1', 'seed': 1, 'value': 0},
            {'dataset': 'D', 'method': 'A', 'metric': 'score', 'unit_id': 'p2', 'seed': 0, 'value': 9}]
    row = build_statistical_results([explicit(rows, uncertainty={'type': 'sd', 'unit': 'unit_id'})])['records'][0]
    assert row['estimate'] == 4.5
    assert row['n_units'] == 2


def test_declared_grid_reports_missing_seed_and_missing_method():
    run = explicit(observations([1, 2]), design={'datasets': ['D'], 'methods': ['A', 'B'],
        'metrics': ['score'], 'seeds': [0, 1, 2]})
    coverage = build_statistical_results([run])['coverage']
    assert not coverage['complete']
    assert coverage['expected_count'] == 2 and coverage['observed_count'] == 1
    assert any(row['method'] == 'B' and row['level'] == 'record' for row in coverage['missing'])
    assert any(row['method'] == 'A' and row.get('seed') == 2 for row in coverage['missing'])
    assert coverage['unit_grid_verified']


def test_unexpected_units_are_not_hidden():
    run = explicit(observations([1, 2]), design={'seeds': [0]})
    coverage = build_statistical_results([run])['coverage']
    assert not coverage['complete']
    assert coverage['unexpected'][0]['seed'] == 1


def test_different_conditions_do_not_get_pooled():
    rows = observations([1, 3], condition={'noise': .1}) + observations([10, 14], condition={'noise': .5})
    result = build_statistical_results([explicit(rows)])
    assert sorted(row['estimate'] for row in result['records']) == [2, 12]


def test_scientific_configuration_separates_runs():
    one, two = explicit(observations([1]), run_id='one'), explicit(observations([4]), run_id='two')
    one['method_context'] = {'model_config': {'width': 8}}
    two['method_context'] = {'model_config': {'width': 16}}
    result = build_statistical_results([one, two])
    assert len(result['records']) == 2
    assert {row['condition']['model_config']['width'] for row in result['records']} == {8, 16}


def test_curve_points_preserve_axes_and_seed_uncertainty():
    rows = observations([2, 4], x=10) + observations([6, 8], x=20)
    result = build_statistical_results([explicit(rows, axes={'x': {'label': 'Training samples', 'unit': 'samples'}})])
    assert {row['x'] for row in result['records']} == {10, 20}
    assert all(row['x_label'] == 'Training samples' and row['x_unit'] == 'samples' for row in result['records'])


def test_summary_only_keeps_reported_sd_without_inventing_interval():
    result = build_statistical_results([{'id': 'r', 'metrics': {'summary': [
        {'dataset': 'D', 'method': 'A', 'accuracy': .8, 'accuracy_std': .04, 'seeds': 3}]}}])
    row = result['records'][0]
    assert row['estimate'] == .8 and row['sd'] == .04
    assert row['se'] is row['ci_low'] is row['ci_high'] is None
    assert row['uncertainty']['type'] == 'reported_sd'
    assert not result['coverage']['unit_grid_verified']


def test_summary_single_seed_zero_sd_is_not_uncertainty():
    row = build_statistical_results([{'id': 'r', 'metrics': {'summary': [
        {'dataset': 'D', 'method': 'A', 'accuracy': .8, 'accuracy_std': 0, 'seeds': 1}]}}])['records'][0]
    assert row['sd'] is None and row['uncertainty']['type'] == 'none'


def test_different_summary_aggregates_cannot_become_two_seeds():
    runs = [{'id': str(index), 'metrics': {'summary': [
        {'dataset': 'D', 'method': 'A', 'accuracy': value, 'seeds': 3}]}}
        for index, value in enumerate([.8, .9])]
    with pytest.raises(ValueError, match='Conflicting summary identity'):
        build_statistical_results(runs)


def test_same_run_summary_must_agree_with_raw_data():
    metrics = {'per_seed': [{'dataset': 'D', 'method': 'A', 'seed': 0, 'accuracy': .8}],
               'summary': [{'dataset': 'D', 'method': 'A', 'accuracy': .9, 'seeds': 1}]}
    with pytest.raises(ValueError, match='summary disagrees'):
        build_statistical_results([{'id': 'r', 'metrics': metrics}])


def test_raw_data_from_all_runs_validates_each_subset_summary():
    runs = [{'id': str(index), 'metrics': {
        'per_seed': [{'dataset': 'D', 'method': 'A', 'seed': index, 'accuracy': value}],
        'summary': [{'dataset': 'D', 'method': 'A', 'accuracy': value, 'seeds': 1}]}}
        for index, value in enumerate([.8, .9])]
    row = build_statistical_results(runs)['records'][0]
    assert row['estimate'] == pytest.approx(.85) and row['n_units'] == 2
    runs[0]['metrics']['summary'][0]['accuracy'] = .4
    with pytest.raises(ValueError, match='summary disagrees'):
        build_statistical_results(runs)


def test_paired_improvement_uses_metric_direction_and_matching_units():
    rows = observations([3, 7, 8], method='candidate') + observations([1, 4, 6], method='baseline')
    result = build_statistical_results([explicit(rows, uncertainty={'type': 't_ci', 'independent': True},
        comparisons=[{'candidate': 'candidate', 'baseline': 'baseline', 'test': 'paired_t'}])])
    contrast = result['comparisons'][0]
    delta = np.array([2, 3, 2])
    assert contrast['improvement'] == pytest.approx(delta.mean())
    assert contrast['n_pairs'] == 3
    assert contrast['p_value'] == pytest.approx(stats.ttest_1samp(delta, 0).pvalue)
    assert contrast['adjusted_p'] == contrast['p_value']


def test_paired_comparison_refuses_unmatched_units():
    rows = observations([3, 7], method='candidate') + observations([1], method='baseline')
    with pytest.raises(ValueError, match='matching statistical unit'):
        build_statistical_results([explicit(rows, comparisons=[{'candidate': 'candidate', 'baseline': 'baseline'}])])


def _object_rows(method, seed, value):
    return [{'dataset': 'D', 'method': method, 'metric': 'score', 'seed': seed,
             'unit_id': unit, 'value': value} for unit in ('p1', 'p2', 'p3')]


def test_paired_comparison_refuses_disjoint_within_object_seed_support():
    rows = _object_rows('B', 0, 0) + _object_rows('A', 1, 10)
    run = explicit(rows,
        design={'datasets': ['D'], 'methods': ['A', 'B'], 'metrics': ['score'], 'units': ['p1', 'p2', 'p3']},
        uncertainty={'type': 'bootstrap', 'unit': 'unit_id', 'independent': True, 'samples': 100},
        comparisons=[{'candidate': 'A', 'baseline': 'B'}])
    with pytest.raises(ValueError, match='seed support'):
        build_statistical_results([run])


@pytest.mark.parametrize('mixed', [('A',), ('B',), ('A', 'B')])
def test_paired_comparison_refuses_unseeded_rows_next_to_seeded_rows(mixed):
    rows = _object_rows('A', 7, 0) + _object_rows('B', 7, 0)
    for method in mixed:
        rows += _object_rows(method, None, 10)
    with pytest.raises(ValueError, match='mix seeded and unseeded'):
        build_statistical_results([explicit(
            rows, uncertainty={'type': 'sd', 'unit': 'unit_id'},
            comparisons=[{'baseline': 'A', 'candidate': 'B'}])])


def test_paired_comparison_refuses_seeded_rows_against_unseeded_rows():
    with pytest.raises(ValueError, match='seed support'):
        build_statistical_results([explicit(
            _object_rows('A', 7, 0) + _object_rows('B', None, 10),
            uncertainty={'type': 'sd', 'unit': 'unit_id'},
            comparisons=[{'baseline': 'A', 'candidate': 'B'}])])


def test_paired_comparison_of_object_only_rows_needs_no_seed():
    result = build_statistical_results([explicit(
        _object_rows('A', None, 1) + _object_rows('B', None, 3),
        uncertainty={'type': 'sd', 'unit': 'unit_id'},
        comparisons=[{'baseline': 'A', 'candidate': 'B'}])])
    assert result['comparisons'][0]['improvement'] == 2
    assert result['comparisons'][0]['n_seeds'] == 0


def test_paired_comparison_with_matched_seed_object_grid_is_zero():
    rows = []
    for seed, value in ((0, 0), (1, 10)):
        rows += _object_rows('A', seed, value) + _object_rows('B', seed, value)
    run = explicit(rows,
        uncertainty={'type': 'bootstrap', 'unit': 'unit_id', 'independent': True, 'samples': 100},
        comparisons=[{'candidate': 'A', 'baseline': 'B'}])
    contrast = build_statistical_results([run])['comparisons'][0]
    assert contrast['improvement'] == 0
    assert contrast['ci_low'] == contrast['ci_high'] == 0

def test_permutation_p_value_is_null_based_not_percentile_tail():
    rows = observations([2, 5, 7], method='candidate') + observations([1, 3, 4], method='baseline')
    contrast = build_statistical_results([explicit(rows, uncertainty={'type': 'sd', 'independent': True},
        comparisons=[{'candidate': 'candidate', 'baseline': 'baseline', 'test': 'permutation',
                      'exchangeable_signs': True}])])['comparisons'][0]
    assert contrast['p_value'] == .25


@pytest.mark.parametrize('pairs', [8, 20])
def test_permutation_p_value_is_invariant_to_unit_conversion(pairs):
    def comparison(scale, unit):
        rows = observations([2 * scale] * pairs, method='candidate')
        rows += observations([scale] * pairs, method='baseline')
        run = explicit(rows, metrics={'score': {'direction': 'higher', 'unit': unit, 'precision': 2}},
                       uncertainty={'type': 'sd', 'independent': True, 'samples': 2000, 'seed': 17},
                       comparisons=[{'candidate': 'candidate', 'baseline': 'baseline',
                                     'test': 'permutation', 'exchangeable_signs': True}])
        return build_statistical_results([run])['comparisons'][0]

    pg = comparison(1, 'pg')
    kg = comparison(1e-15, 'kg')
    assert kg['improvement'] == pytest.approx(pg['improvement'] * 1e-15, rel=1e-12, abs=0)
    assert pg['p_value'] == kg['p_value']
    assert pg['adjusted_p'] == kg['adjusted_p'] == pg['p_value']
    if pairs == 8:
        assert pg['p_value'] == 2 / 256
    else:
        assert 0 < pg['p_value'] < 0.01


def test_holm_family_accounts_for_all_declared_tests():
    rows = observations([6, 8, 10, 12], method='candidate')
    rows += observations([1, 4, 6, 7], method='B')
    rows += observations([5, 7, 9, 10], method='C')
    result = build_statistical_results([explicit(rows, uncertainty={'type': 'sd', 'independent': True},
        comparisons=[{'candidate': 'candidate', 'baseline': baseline, 'test': 'paired_t', 'family': 'main'}
                     for baseline in ['B', 'C']])])
    ordered = sorted(result['comparisons'], key=lambda row: row['p_value'])
    assert ordered[0]['adjusted_p'] == pytest.approx(min(1, 2 * ordered[0]['p_value']))
    assert ordered[1]['adjusted_p'] == pytest.approx(min(1, max(2 * ordered[0]['p_value'], ordered[1]['p_value'])))
    assert all(row['multiplicity']['size'] == 2 for row in ordered)


def test_legacy_comparison_reorients_ci_but_does_not_promote_bootstrap_tail():
    metrics = {'summary': [{'dataset': 'D', 'method': method, 'brier': value, 'seeds': 3}
                           for method, value in [('new', .1), ('old', .2)]],
               'comparisons': [{'dataset': 'D', 'metric': 'brier', 'candidate': 'new', 'baseline': 'old',
                                'difference': -.1, 'ci_low': -.15, 'ci_high': -.05, 'confidence': .95,
                                'unique_test_objects': 100, 'p_bootstrap': .01, 'p_holm': .02}]}
    contrast = build_statistical_results([{'id': 'r', 'metrics': metrics}])['comparisons'][0]
    assert contrast['improvement'] == .1
    assert contrast['ci_low'] == .05 and contrast['ci_high'] == .15
    assert contrast['p_value'] is contrast['adjusted_p'] is None
    analysis = publication_analysis([{'id': 'r', 'metrics': metrics}])
    imported = build_statistical_results([analysis])['comparisons'][0]
    assert imported['uncertainty'] == contrast['uncertainty']
    assert imported['sampling_unit'] == 'reported paired object'


def test_legacy_single_object_comparison_keeps_effect_but_drops_interval():
    metrics = {'summary': [{'dataset': 'D', 'method': method, 'brier': value, 'seeds': 3}
                           for method, value in [('new', .1), ('old', .2)]],
               'comparisons': [{'dataset': 'D', 'metric': 'brier', 'candidate': 'new', 'baseline': 'old',
                                'difference': -.1, 'ci_low': -.1, 'ci_high': -.1, 'confidence': .95,
                                'unique_test_objects': 1, 'p_bootstrap': .001, 'p_holm': .001}]}
    contrast = build_statistical_results([{'id': 'r', 'metrics': metrics}])['comparisons'][0]
    assert contrast['improvement'] == .1
    assert contrast['n_pairs'] == 1
    assert contrast['ci_low'] is contrast['ci_high'] is contrast['confidence'] is None
    assert contrast['uncertainty']['type'] == 'none'
    assert all(ref['pointer'] not in {'/comparisons/0/ci_low', '/comparisons/0/ci_high',
                                      '/comparisons/0/confidence'} for ref in contrast['source_locations'])


def test_attach_binds_every_derived_value_to_real_pointer_and_original_source():
    runs = [explicit(observations([2, 4, 8]), uncertainty={'type': 't_ci', 'independent': True})]
    supplied = bundle(runs)
    original_ids = {metric['id'] for metric in supplied['metrics']}
    assert attach_statistical_evidence(supplied) is supplied
    derived = [metric for metric in supplied['metrics'] if metric.get('artifact') == 'statistical_results']
    assert derived
    for metric in derived:
        assert resolve_pointer(supplied['statistics'], metric['pointer']) == metric['value']
        assert metric['source_refs'] and set(metric['source_refs']) <= original_ids
        assert metric['run_id'] in {'r'}
    record = supplied['statistics']['records'][0]
    assert set(('estimate', 'sd', 'se', 'ci_low', 'ci_high', 'n_units', 'n_seeds')) <= set(record['refs'])
    for field, identifier in record['refs'].items():
        metric = next(metric for metric in derived if metric['id'] == identifier)
        assert metric['value'] == record[field]


def test_attach_is_idempotent_and_missing_bindings_fail_atomically():
    supplied = bundle([explicit(observations([1, 2]))])
    attach_statistical_evidence(supplied)
    once = deepcopy(supplied)
    attach_statistical_evidence(supplied)
    assert supplied == once
    broken = bundle([explicit(observations([1, 2]))])
    broken['metrics'] = []
    before = deepcopy(broken)
    with pytest.raises(ValueError, match='unbound original'):
        attach_statistical_evidence(broken)
    assert broken == before


def test_unknown_metrics_keep_existing_workflow():
    supplied = {'runs': [{'id': 'r', 'metrics': {'custom': 4}}], 'metrics': []}
    original = deepcopy(supplied)
    attach_statistical_evidence(supplied)
    assert supplied == original


@pytest.mark.parametrize('value', [float('nan'), float('inf'), True])
def test_invalid_observations_cannot_enter_tables(value):
    with pytest.raises(ValueError, match='finite numeric'):
        build_statistical_results([explicit(observations([value]))])


def test_metric_definition_conflicts_are_rejected():
    one, two = explicit(observations([1]), run_id='one'), explicit(observations([2]), run_id='two')
    two['metrics']['statistics']['metrics']['score']['direction'] = 'lower'
    with pytest.raises(ValueError, match='Conflicting definition'):
        build_statistical_results([one, two])


def test_unknown_direction_is_never_guessed():
    run = explicit(observations([1]))
    run['metrics']['statistics']['metrics'] = {}
    with pytest.raises(ValueError, match='requires direction'):
        build_statistical_results([run])


def publication_analysis(runs):
    return {'id': 'analysis', 'metrics': {'analysis_type': 'publication',
        'statistical_results': build_statistical_results(runs),
        'source_run_ids': [run['id'] for run in runs]}}


def test_computed_analysis_can_be_the_only_paper_evidence():
    raw = explicit(observations([2, 5, 11]), uncertainty={'type': 't_ci', 'independent': True})
    analysis = publication_analysis([raw])
    original = analysis['metrics']['statistical_results']['records'][0]
    computed = build_statistical_results([analysis])['records'][0]
    for field in ['estimate', 'sd', 'se', 'ci_low', 'ci_high', 'confidence', 'n_units', 'n_seeds']:
        assert computed[field] == original[field]
    assert computed['uncertainty'] == original['uncertainty']
    assert all(location['run_id'] == 'analysis' and
               location['pointer'].startswith('/statistical_results/records/0/')
               for location in computed['source_locations'])


@pytest.mark.parametrize('change', [
    {'n_seeds': 50}, {'n_seeds': 2}, {'n_seeds': 0},
    {'n_units': 4, 'n_seeds': None}, {'sampling_unit': 'unit_id'},
])
def test_computed_sampling_conflicts_do_not_reach_paper_evidence(change):
    raw = explicit(observations([2, 5, 11]), uncertainty={'type': 't_ci', 'independent': True})
    analysis = publication_analysis([raw])
    analysis['metrics']['statistical_results']['records'][0].update(change)
    supplied = bundle([analysis])
    before = deepcopy(supplied)
    with pytest.raises(ValueError, match='sampling|n_observations'):
        attach_statistical_evidence(supplied)
    assert supplied == before


def test_computed_sampling_counts_remain_distinct_for_repeated_objects():
    rows = observations([2, 5, 11], unit_id='a') + observations([1, 4, 7], unit_id='b')
    analysis = publication_analysis([explicit(rows, uncertainty={'unit': 'unit_id'})])
    row = build_statistical_results([analysis])['records'][0]
    assert (row['n_units'], row['n_seeds'], row['n_observations']) == (2, 3, 6)
    analysis['metrics']['statistical_results']['records'][0]['n_seeds'] = 7
    with pytest.raises(ValueError, match='n_observations'):
        build_statistical_results([analysis])

    for row in rows:
        row['unit_id'] += str(row.pop('seed'))
    analysis = publication_analysis([explicit(rows, uncertainty={'unit': 'unit_id'})])
    row = build_statistical_results([analysis])['records'][0]
    assert row['n_units'] == 6 and row['n_seeds'] == 0


def test_computed_sampling_checks_complementary_counts_after_merge():
    raw = explicit(observations([2, 5, 11]))
    first = publication_analysis([raw])
    second = publication_analysis([raw])
    second['id'] = 'other'
    first['metrics']['statistical_results']['records'][0]['n_seeds'] = None
    second['metrics']['statistical_results']['records'][0].update(n_units=None, n_seeds=2)
    assert build_statistical_results([first])['records'][0]['n_seeds'] is None
    assert build_statistical_results([second])['records'][0]['n_units'] is None
    for runs in ([first, second], [second, first]):
        with pytest.raises(ValueError, match='sampling'):
            build_statistical_results(runs)


def test_computed_overlapping_sample_counts_must_match_exactly():
    def summary(n):
        return {'id': str(n), 'metrics': {'summary': [
            {'dataset': 'D', 'method': 'A', 'accuracy': .8, 'n': n}]}}

    with pytest.raises(ValueError, match='disagree on n_units'):
        build_statistical_results([summary(10**11), publication_analysis([summary(10**11 + 1)])])


def test_computed_se_supplies_its_own_sampling_declaration_when_merged():
    raw = explicit(observations([2, 5, 11]))
    reported = publication_analysis([explicit(observations([2, 5, 11]),
                                              uncertainty={'type': 'se', 'independent': True})])
    row = build_statistical_results([raw, reported])['records'][0]
    assert row['se'] == pytest.approx(row['sd'] / math.sqrt(3))
    assert row['uncertainty']['type'] == 'se'
    assert row['uncertainty']['independent'] is True


@pytest.mark.parametrize('kind', ['se', 't_ci', 'bootstrap'])
@pytest.mark.parametrize('independent', [False, 1, None])
def test_computed_inference_requires_explicit_independence(kind, independent):
    raw = explicit(observations([2, 5, 11]), uncertainty={'type': kind, 'independent': True})
    analysis = publication_analysis([raw])
    uncertainty = analysis['metrics']['statistical_results']['records'][0]['uncertainty']
    if independent is None:
        del uncertainty['independent']
    else:
        uncertainty['independent'] = independent
    with pytest.raises(ValueError, match='independent'):
        build_statistical_results([analysis])


@pytest.mark.parametrize('kind, fields', [
    ('reported_ci', {'ci_low': .63, 'ci_high': .89, 'confidence': .95}),
    ('reported_se', {'se': .05}),
])
def test_reported_uncertainty_retains_external_sampling_scope(kind, fields):
    uncertainty = {'type': kind, 'unit': 'unit_id', 'scope': 'Cluster-adjusted across five sites',
                   'independent': False, 'confidence': fields.get('confidence')}
    record = {'dataset': 'D', 'method': 'A', 'metric': 'accuracy', 'estimate': .8,
              'n_units': 20, 'n_observations': 20, 'uncertainty': uncertainty, **fields}
    run = {'id': 'external', 'metrics': {'statistical_results': {'records': [record]}}}
    row = build_statistical_results([run])['records'][0]
    assert row['uncertainty'] == uncertainty
    assert row['sampling_unit'] == 'unit_id'
    assert all(row[key] == value for key, value in fields.items())


def test_computed_paired_sampling_checked_even_without_a_hypothesis_test():
    rows = observations([2, 5, 11], method='A') + observations([1, 4, 7], method='B')
    analysis = publication_analysis([explicit(rows, comparisons=[{
        'candidate': 'A', 'baseline': 'B', 'uncertainty': {'type': 't_ci', 'independent': True}}])])
    contrast = analysis['metrics']['statistical_results']['comparisons'][0]
    contrast['n_pairs'] = 2
    with pytest.raises(ValueError, match='sampling'):
        build_statistical_results([analysis])
    contrast['n_pairs'] = 3
    contrast['uncertainty']['independent'] = False
    with pytest.raises(ValueError, match='independent'):
        build_statistical_results([analysis])


def test_computed_and_original_evidence_merge_without_double_counting():
    raw = explicit(observations([2, 5, 11]), uncertainty={'type': 't_ci', 'independent': True})
    analysis = publication_analysis([raw])
    result = build_statistical_results([raw, analysis])
    assert len(result['records']) == 1
    assert result['records'][0]['n_units'] == 3
    assert result['records'][0]['n_observations'] == 3
    assert {location['run_id'] for location in result['records'][0]['source_locations']} == {'r', 'analysis'}
    assert 'counted once' in result['records'][0]['overlap_policy']


def test_computed_conflicting_interval_is_rejected():
    raw = explicit(observations([2, 5, 11]), uncertainty={'type': 't_ci', 'independent': True})
    analysis = publication_analysis([raw])
    analysis['metrics']['statistical_results']['records'][0]['ci_high'] += 1
    with pytest.raises(ValueError, match='disagree on ci_high'):
        build_statistical_results([raw, analysis])


def test_computed_conflicting_nested_confidence_is_rejected():
    raw = explicit(observations([1, 2, 3]), uncertainty={'type': 't_ci', 'unit': 'seed', 'independent': True, 'confidence': .95})
    analysis = publication_analysis([raw])
    original = analysis['metrics']['statistical_results']['records'][0]
    assert original['confidence'] == .95
    analysis['metrics']['statistical_results']['records'][0]['uncertainty']['confidence'] = .99
    with pytest.raises(ValueError, match='nested uncertainty confidence'):
        build_statistical_results([analysis])
    # A consistent editable artifact keeps its actual interval and renders 95%.
    from research.figures.statistical import uncertainty_notes
    consistent = publication_analysis([raw])
    assert any(note.startswith('95% CI (Student-t, across seed)') for note in uncertainty_notes(
        [build_statistical_results([consistent])['records'][0]]))


def test_computed_original_sources_are_rebound_to_actual_analysis_artifact():
    raw = explicit(observations([2, 5, 11]), uncertainty={'type': 't_ci', 'independent': True})
    analysis = publication_analysis([raw])
    supplied = bundle([analysis])
    attach_statistical_evidence(supplied)
    original_lookup = {metric['id']: metric for metric in supplied['metrics'] if metric.get('artifact') != 'statistical_results'}
    for ref in supplied['statistics']['records'][0]['source_refs']:
        assert original_lookup[ref]['run_id'] == 'analysis'
        assert original_lookup[ref]['pointer'].startswith('/statistical_results/records/0/')
    for metric in supplied['metrics']:
        if metric.get('artifact') == 'statistical_results':
            assert resolve_pointer(supplied['statistics'], metric['pointer']) == metric['value']


def test_computed_analysis_preserves_missing_grid_status():
    raw = explicit(observations([2, 5]), design={'datasets': ['D'], 'methods': ['A', 'B'], 'seeds': [0, 1, 2]})
    analysis = publication_analysis([raw])
    result = build_statistical_results([analysis])
    assert not result['coverage']['complete']
    assert any(row['method'] == 'B' and row['level'] == 'record' for row in result['coverage']['missing'])
    assert any(row['method'] == 'A' and row.get('seed') == 2 for row in result['coverage']['missing'])
    assert result['coverage']['expected_count'] == 2


def test_computed_paired_contrasts_preserve_actual_ci_and_holm_adjustment():
    rows = observations([3, 7, 8], method='candidate') + observations([1, 4, 6], method='baseline')
    raw = explicit(rows, uncertainty={'type': 't_ci', 'independent': True},
                   comparisons=[{'candidate': 'candidate', 'baseline': 'baseline', 'test': 'paired_t'}])
    analysis = publication_analysis([raw])
    before = analysis['metrics']['statistical_results']['comparisons'][0]
    result = build_statistical_results([analysis])
    contrast = result['comparisons'][0]
    for field in ('improvement', 'ci_low', 'ci_high', 'n_pairs', 'p_value', 'adjusted_p'):
        assert contrast[field] == before[field]
    assert contrast['multiplicity'] == before['multiplicity']
    merged = build_statistical_results([raw, analysis])
    assert len(merged['comparisons']) == 1
    assert merged['comparisons'][0]['n_pairs'] == 3


@pytest.mark.parametrize('test', ['paired_t', 'permutation'])
def test_computed_single_pair_cannot_report_hypothesis_test(test):
    rows = observations([2], method='candidate') + observations([1], method='baseline')
    request = {'candidate': 'candidate', 'baseline': 'baseline'}
    raw = explicit(rows, uncertainty={'type': 'sd', 'independent': True},
                   comparisons=[request])
    analysis = publication_analysis([raw])
    comparison = analysis['metrics']['statistical_results']['comparisons'][0]
    assert comparison['n_pairs'] == comparison['n_units'] == 1
    comparison.update(test=test, p_value=.001, adjusted_p=.001, family='main')
    with pytest.raises(ValueError, match='at least two independent pairs'):
        build_statistical_results([analysis])

    # The raw inference path enforces the same minimum independent sample size.
    request.update(test=test, exchangeable_signs=True)
    with pytest.raises(ValueError, match='at least two independent pairs'):
        build_statistical_results([raw])


@pytest.mark.parametrize('count_field', ['n_pairs', 'n_units'])
@pytest.mark.parametrize('test_fields', [
    {'test': 'paired_t'},
    {'p_value': .001},
    {'adjusted_p': .001},
])
def test_computed_single_pair_rejects_partial_test_metadata(count_field, test_fields):
    rows = observations([2], method='candidate') + observations([1], method='baseline')
    analysis = publication_analysis([explicit(rows, comparisons=[
        {'candidate': 'candidate', 'baseline': 'baseline'}])])
    comparison = analysis['metrics']['statistical_results']['comparisons'][0]
    # Guard each explicit count independently, including a conflicting count.
    comparison.update(n_pairs=2, n_units=2)
    comparison[count_field] = 1
    comparison.update(test_fields)
    with pytest.raises(ValueError, match='at least two independent pairs'):
        build_statistical_results([analysis])


def test_computed_single_pair_descriptive_comparison_is_allowed():
    rows = observations([2], method='candidate') + observations([1], method='baseline')
    analysis = publication_analysis([explicit(rows, comparisons=[
        {'candidate': 'candidate', 'baseline': 'baseline'}])])
    result = build_statistical_results([analysis])['comparisons'][0]
    assert result['n_pairs'] == result['n_units'] == 1
    assert result['improvement'] == 1
    assert result['test'] is result['p_value'] is result['adjusted_p'] is None


@pytest.mark.parametrize('test', ['paired_t', 'permutation'])
def test_computed_two_pair_hypothesis_test_round_trips(test):
    rows = observations([2, 5], method='candidate') + observations([1, 2], method='baseline')
    analysis = publication_analysis([explicit(rows, uncertainty={'type': 'sd', 'independent': True},
        comparisons=[{'candidate': 'candidate', 'baseline': 'baseline', 'test': test,
                      'exchangeable_signs': True}])])
    before = analysis['metrics']['statistical_results']['comparisons'][0]
    after = build_statistical_results([analysis])['comparisons'][0]
    expected = stats.ttest_1samp([1, 3], 0).pvalue if test == 'paired_t' else .5
    assert after['n_pairs'] == after['n_units'] == 2
    assert after['p_value'] == pytest.approx(expected)
    assert after['adjusted_p'] == before['adjusted_p'] == before['p_value']
    assert after['multiplicity'] == before['multiplicity']


def declared_family_runs():
    def run(run_id, x):
        rows = []
        for method, value in (('A', 1), ('B', 0)):
            rows += observations([value] * 6, method=method, x=x)
        return explicit(rows, run_id=run_id,
                        uncertainty={'type': 'sd', 'unit': 'seed', 'independent': True},
                        comparisons=[{'candidate': 'A', 'baseline': 'B', 'test': 'permutation',
                                      'exchangeable_signs': True, 'family': 'samefamily'}])
    return run('a', 1), run('b', 2)


def test_combined_computed_family_recomputes_holm_over_declared_union():
    run_a, run_b = declared_family_runs()
    raw = build_statistical_results([run_a, run_b])
    expected = sorted((row['p_value'], row['adjusted_p'], row['multiplicity']['size'], row['multiplicity']['family'])
                      for row in raw['comparisons'])
    assert expected == [(1 / 32, 1 / 16, 2, 'samefamily')] * 2
    analyses = publication_analysis([run_a]), publication_analysis([run_b])
    analyses[0]['id'], analyses[1]['id'] = 'analysis-a', 'analysis-b'
    for analysis in analyses:
        single = analysis['metrics']['statistical_results']['comparisons'][0]
        assert single['adjusted_p'] == single['p_value'] == 1 / 32
        assert single['multiplicity']['size'] == 1
    combined = build_statistical_results(list(analyses))['comparisons']
    actual = sorted((row['p_value'], row['adjusted_p'], row['multiplicity']['size'], row['multiplicity']['family'])
                    for row in combined)
    assert actual == expected
    # The stale corrected value is no longer bound to the source artifact.
    assert all(location['pointer'].rsplit('/', 1)[-1] != 'adjusted_p'
               for row in combined for location in row['source_locations'])


def test_combined_computed_family_requires_complete_membership():
    run_a, run_b = declared_family_runs()
    analysis = publication_analysis([run_a, run_b])
    analysis['metrics']['statistical_results']['comparisons'].pop(1)
    with pytest.raises(ValueError, match='family'):
        build_statistical_results([analysis])


def test_computed_result_does_not_replace_known_sd_with_new_estimate():
    raw = explicit(observations([2, 5, 11]))
    analysis = publication_analysis([raw])
    analysis['metrics']['statistical_results']['records'][0]['estimate'] = 99
    with pytest.raises(ValueError, match='disagree on estimate'):
        build_statistical_results([raw, analysis])


def test_display_precision_is_explicit_and_counts_are_integers():
    run = explicit(observations([1.234, 2.345]))
    run['metrics']['statistics']['metrics']['score']['precision'] = 0
    supplied = attach_statistical_evidence(bundle([run]))
    record = supplied['statistics']['records'][0]
    metric_index = {metric['id']: metric for metric in supplied['metrics']}
    assert metric_index[record['refs']['estimate']]['precision'] == 0
    assert metric_index[record['refs']['estimate']]['format'] == '.0g'
    assert metric_index[record['refs']['n_units']]['format'] == '.0f'


def test_redundant_summaries_from_multiple_runs_never_create_observations():
    raw = {'id': 'raw', 'metrics': {'per_seed': [
        {'dataset': 'D', 'method': 'A', 'seed': 0, 'accuracy': .8},
        {'dataset': 'D', 'method': 'A', 'seed': 1, 'accuracy': .9}]}}
    summaries = [{'id': f's{index}', 'metrics': {'summary': [
        {'dataset': 'D', 'method': 'A', 'accuracy': .85, 'accuracy_std': math.sqrt(.005), 'seeds': 2}]}}
        for index in range(2)]
    result = build_statistical_results([raw, *summaries])
    assert len(result['records']) == 1
    assert result['records'][0]['n_units'] == 2
    assert {location['run_id'] for location in result['records'][0]['source_locations']} == {'raw', 's0', 's1'}


def test_original_metric_tokens_must_match_actual_run_values():
    supplied = bundle([explicit(observations([1, 2]))])
    source = next(metric for metric in supplied['metrics'] if metric['pointer'].endswith('/value'))
    source['value'] = 100
    before = deepcopy(supplied)
    with pytest.raises(ValueError, match='binding disagrees'):
        attach_statistical_evidence(supplied)
    assert supplied == before


def comparison_context(version, **overrides):
    return {'comparison_signature': {
        'dataset': 'D', 'dataset_version': version, 'split': 'heldout', 'metric': 'score',
        'evaluation_protocol': 'fixed', 'statistical_unit': 'seed',
        'budget': {'evaluations': 10}, **overrides}}


def test_incompatible_declared_dataset_versions_are_not_pooled():
    first = explicit(observations([0, 2]), run_id='a')
    first['method_context'] = comparison_context('v1')
    second = explicit([{**observations([10])[0], 'seed': 2}], run_id='b')
    second['method_context'] = comparison_context('v2')
    result = build_statistical_results([first, second])
    assert len(result['records']) == 2
    by_version = {row['condition']['comparison_scope']['dataset_version']: row
                  for row in result['records']}
    assert set(by_version) == {'v1', 'v2'}
    assert by_version['v1']['estimate'] == 1 and by_version['v1']['n_units'] == 2
    assert by_version['v2']['estimate'] == 10 and by_version['v2']['n_units'] == 1
    assert {location['run_id'] for location in by_version['v1']['source_locations']} == {'a'}
    assert {location['run_id'] for location in by_version['v2']['source_locations']} == {'b'}
    assert len(result['groups']) == 2 and result['coverage']['complete']


def test_matching_declared_dataset_versions_still_pool_repetitions():
    first = explicit(observations([0, 2]), run_id='a')
    first['method_context'] = comparison_context('v1')
    second = explicit([{**observations([10])[0], 'seed': 2}], run_id='b')
    second['method_context'] = comparison_context('v1')
    result = build_statistical_results([first, second])
    assert len(result['records']) == 1
    row = result['records'][0]
    assert row['estimate'] == 4 and row['n_units'] == 3
    assert row['condition']['comparison_scope']['dataset_version'] == 'v1'
    assert {location['run_id'] for location in row['source_locations']} == {'a', 'b'}


@pytest.mark.parametrize('field,left,right', [
    ('split', 'heldout', 'test'),
    ('evaluation_protocol', 'fixed', 'adaptive'),
    ('statistical_unit', 'seed', 'unit_id'),
    ('budget', {'evaluations': 10}, {'evaluations': 20}),
])
def test_other_declared_comparison_scope_differences_are_not_pooled(field, left, right):
    first = explicit(observations([0, 2]), run_id='a')
    first['method_context'] = comparison_context('v1', **{field: left})
    second = explicit([{**observations([10])[0], 'seed': 2}], run_id='b')
    second['method_context'] = comparison_context('v1', **{field: right})
    assert len(build_statistical_results([first, second])['records']) == 2


def test_row_conditions_keep_declared_comparison_scope():
    first = explicit(observations([1], condition='nominal'), run_id='a')
    first['method_context'] = comparison_context('v1')
    second = explicit([{**observations([99], condition='nominal')[0], 'seed': 1}], run_id='b')
    second['method_context'] = comparison_context('v2')
    result = build_statistical_results([first, second])
    assert len(result['records']) == 2
    by_version = {row['condition']['comparison_scope']['dataset_version']: row
                  for row in result['records']}
    assert set(by_version) == {'v1', 'v2'}
    for version, value, run_id in (('v1', 1, 'a'), ('v2', 99, 'b')):
        row = by_version[version]
        assert row['condition']['row_condition'] == 'nominal'
        assert row['condition']['comparison_scope']['dataset_version'] == version
        assert row['estimate'] == value and row['n_units'] == 1
        assert {location['run_id'] for location in row['source_locations']} == {run_id}
    assert len(result['groups']) == 2


def test_row_condition_conflicting_with_declared_scope_is_rejected():
    run = explicit(observations([1], condition={'comparison_scope': {'dataset_version': 'v2'}}), run_id='a')
    run['method_context'] = comparison_context('v1')
    with pytest.raises(ValueError, match='comparison scope'):
        build_statistical_results([run])


def _legacy_brier_contrast(left, right, difference, *, run_id='r', condition=None, x=None,
                           left_seeds=None, right_seeds=None, metric='brier'):
    rows = [{'dataset': 'D', 'method': method, 'seed': seed, metric: value,
             'condition': condition, 'x': x}
            for method, values, seeds in (('A', left, left_seeds), ('B', right, right_seeds))
            for seed, value in zip(range(len(values)) if seeds is None else seeds, values)]
    contrast = {'dataset': 'D', 'metric': metric, 'candidate': 'A', 'baseline': 'B',
                'condition': condition, 'x': x, 'difference': difference,
                'unique_test_objects': 4, 'paired_predictions': 8}
    return {'id': run_id, 'metrics': {'per_seed': rows, 'comparisons': [contrast]}}


@pytest.mark.parametrize(('left', 'right', 'difference'), [
    ([.1, .1], [.9, .9], .8),  # Maintainer's two same-direction seeds.
    ([.9, .9], [.1, .1], -.8),  # Reversed direction.
    ([.1, .4], [.9, .4], .1),  # One equal seed cannot reverse a common-weight contrast.
    ([.1, .2], [.9, .8], .1),  # Unequal but consistently negative paired differences.
])
def test_legacy_brier_rejects_opposite_paired_direction(left, right, difference):
    run = _legacy_brier_contrast(left, right, difference)
    original = deepcopy(run)
    with pytest.raises(ValueError, match='Reported paired Brier difference contradicts'):
        build_statistical_results([run])
    assert run == original


def test_legacy_brier_contradiction_is_run_local_and_scoped_to_condition_and_x():
    run = _legacy_brier_contrast([.1, .1], [.9, .9], .8, condition='C', x=10)
    other = _legacy_brier_contrast([.9, .9, .9], [.1, .1, .1], .8,
                                   run_id='other', condition='C', x=10,
                                   left_seeds=[2, 3, 4], right_seeds=[2, 3, 4])
    other['metrics']['comparisons'] = []
    # The global equal-seed mean now favors B, but r's own paired rows favor A.
    with pytest.raises(ValueError, match='Reported paired Brier difference contradicts'):
        build_statistical_results([run, other])


def test_legacy_brier_contradiction_rejects_before_attaching_publication_evidence():
    run = _legacy_brier_contrast([.1, .1], [.9, .9], .8)
    contrast = run['metrics']['comparisons'][0]
    contrast.update(ci_low=.7, ci_high=.9, confidence=.95)
    evidence = bundle([run])
    original = deepcopy(evidence)
    with pytest.raises(ValueError, match='Reported paired Brier difference contradicts'):
        attach_statistical_evidence(evidence)
    assert evidence == original


@pytest.mark.parametrize(('left', 'right', 'difference', 'options'), [
    ([.1, .2], [.9, .8], -.7, {}),  # Compatible direction, not exact seed-mean equality.
    ([.1, .8], [.9, .3], .24, {}),  # Positive object-weighted contrast; equal-seed mean negative.
    ([.1, .1], [.9, .9], .8, {'left_seeds': [0, 1], 'right_seeds': [0, 2]}),
    ([.1, .1], [.9, .9], .8, {'metric': 'auc'}),  # Non-additive metric: no Brier weighting contract.
    ([.5, .5], [.5, .5], .01, {}),  # No strict observed direction; raw scope unresolved.
    ([.1, .1], [.9, .9], 1e-13, {}),  # Numerical-zero reported difference.
])
def test_legacy_brier_direction_guard_preserves_nonreconstructable_controls(left, right, difference, options):
    run = _legacy_brier_contrast(left, right, difference, **options)
    result = build_statistical_results([run])
    expected = difference if options.get('metric') == 'auc' else -difference
    assert result['comparisons'][0]['improvement'] == pytest.approx(expected)


def test_legacy_brier_does_not_use_seed_observations_from_other_run():
    run = _legacy_brier_contrast([.1, .1], [.9, .9], .8)
    other = {'id': 'other', 'metrics': {'per_seed': run['metrics'].pop('per_seed')}}
    run['metrics']['summary'] = [
        {'dataset': 'D', 'method': method, 'brier': value, 'seeds': 2}
        for method, value in [('A', .1), ('B', .9)]]
    run['method_context'] = {'statistics': {'duplicate_policy': 'merge_identical'}}
    comparison = build_statistical_results([run, other])['comparisons'][0]
    assert comparison['improvement'] == -.8


def test_legacy_brier_unequal_seed_weights_from_actual_prediction_producer():
    import pandas as pd
    from research.analysis.statistics import paired_comparison, scores

    rows = []
    seed_scores = [(0, 1, .1, .9), (1, 4, .8, .3)]
    for seed, n, a, b in seed_scores:
        for sample_id in range(n):
            for method, value in [('A', a), ('B', b)]:
                rows.append({'seed': seed, 'sample_id': str(sample_id), 'method': method,
                             'y_true': 0, 'probability': math.sqrt(value)})
    frame = pd.DataFrame(rows)
    contrast = paired_comparison(frame, 'A', 'B', samples=100)
    contrast['dataset'] = 'D'
    per_seed = [{'dataset': 'D', 'seed': int(seed), 'method': method,
                 **scores(group.y_true, group.probability)}
                for (seed, method), group in frame.groupby(['seed', 'method'])]
    run = {'id': 'r', 'metrics': {'per_seed': per_seed, 'comparisons': [contrast]}}
    result = build_statistical_results([run])
    method_scores = {row['method']: row['estimate'] for row in result['records'] if row['metric'] == 'brier'}
    assert method_scores['A'] < method_scores['B']  # Equal seed mean favors A.
    assert contrast['difference'] == pytest.approx(.24)  # Prediction count weights favor B.
    assert result['comparisons'][0]['improvement'] == pytest.approx(-.24)


def test_legacy_brier_direction_guard_keeps_other_conditions_and_x_separate():
    run = _legacy_brier_contrast([.1, .1], [.9, .9], -.8, condition='C', x=10)
    for condition, x in [('other', 10), ('C', 20)]:
        unrelated = _legacy_brier_contrast([.9, .9], [.1, .1], .8, condition=condition, x=x)
        run['metrics']['per_seed'].extend(unrelated['metrics']['per_seed'])
    result = build_statistical_results([run])
    assert len(result['records']) == 6
    assert result['comparisons'][0]['improvement'] == .8
    assert result['comparisons'][0]['condition'] == 'C'
    assert result['comparisons'][0]['x'] == 10


@pytest.mark.parametrize('direction', ['higher', 'lower'])
@pytest.mark.parametrize('sampling_unit', ['seed', 'unit_id'])
def test_computed_paired_contrast_matches_own_recomputed_records(direction, sampling_unit):
    rows = observations([1, 2, 3], method='A') + observations([10, 12, 14], method='B')
    if sampling_unit == 'unit_id':
        for row in rows:
            row['unit_id'] = f'object-{row["seed"]}'
    raw = explicit(rows, uncertainty={'type': 't_ci', 'unit': sampling_unit, 'independent': True},
                   comparisons=[{'candidate': 'B', 'baseline': 'A', 'test': 'paired_t'}])
    raw['metrics']['statistics']['metrics']['score']['direction'] = direction
    analysis = publication_analysis([raw])
    comparison = analysis['metrics']['statistical_results']['comparisons'][0]
    expected = 10 if direction == 'higher' else -10
    assert build_statistical_results([analysis])['comparisons'][0]['improvement'] == expected
    comparison.update(improvement=-expected,
                      ci_low=-comparison['ci_high'], ci_high=-comparison['ci_low'])
    with pytest.raises(ValueError, match='Computed paired improvement contradicts'):
        build_statistical_results([analysis])


@pytest.mark.parametrize('other_support', ['scope', 'aggregation', 'sources', 'origin'])
def test_computed_different_comparison_support_is_not_inferred(other_support):
    raw = explicit(observations([1, 2, 3], method='A') + observations([10, 12, 14], method='B'),
                   comparisons=[{'candidate': 'B', 'baseline': 'A'}])
    analysis = publication_analysis([raw])
    computed = analysis['metrics']['statistical_results']
    comparison = computed['comparisons'][0]
    comparison['improvement'] = -2
    if other_support == 'scope':
        comparison['uncertainty']['scope'] = 'A distinct matched subset'
    elif other_support == 'aggregation':
        comparison['uncertainty']['aggregation'] = 'Prediction-weighted unit means'
    elif other_support == 'sources':
        # Same counts, but different raw observations; not the same support.
        comparison['source_locations'] = [dict(location, run_id='other') for location in comparison['source_locations']]
    elif other_support == 'origin':
        comparison['origin'] = 'reported_comparison'
    assert build_statistical_results([analysis])['comparisons'][0]['improvement'] == -2


def test_computed_contrast_cancellation_is_not_a_contradiction():
    # Separately accumulated means can lose a small paired difference.
    raw = explicit(observations([1e16, 1e16, -1e16], method='A')
                   + observations([1e16, 1e16 + 2, -1e16], method='B'),
                   comparisons=[{'candidate': 'B', 'baseline': 'A'}])
    analysis = publication_analysis([raw])
    computed = analysis['metrics']['statistical_results']
    contrast = computed['comparisons'][0]['improvement']
    difference = computed['records'][1]['estimate'] - computed['records'][0]['estimate']
    assert contrast != difference
    assert build_statistical_results([analysis])['comparisons'][0]['improvement'] == contrast


def test_computed_paired_contrast_with_equal_counts_but_distinct_support():
    # Both aggregates are real outputs with exactly three pairs and the same
    # default inferential scope, but derived from distinct supplied observations.
    def raw(left, right, run_id):
        return explicit(observations(left, method='A') + observations(right, method='B'),
                        run_id=run_id, comparisons=[{'candidate': 'B', 'baseline': 'A'}])

    analysis = publication_analysis([raw([1, 2, 3], [10, 12, 14], 'full')])
    subset = publication_analysis([raw([8, 7, 6], [1, 2, 3], 'matched-subset')])
    analysis['metrics']['statistical_results']['comparisons'] = subset['metrics']['statistical_results']['comparisons']
    result = build_statistical_results([analysis])
    assert result['records'][0]['estimate'] == 2
    assert result['records'][1]['estimate'] == 12
    assert result['comparisons'][0]['improvement'] == -5


def test_computed_paired_contrast_matches_records_with_distinct_repeated_counts():
    # Unit means are still equal weighted when repeat counts differ by method.
    rows = observations([1, 2, 3], method='A', unit_id='x')
    rows += observations([10, 12, 14], method='B', unit_id='x')
    rows.append(dict(rows[0], unit_id='y', value=5))
    raw = explicit(rows, uncertainty={'unit': 'seed'},
                   comparisons=[{'candidate': 'B', 'baseline': 'A'}])
    analysis = publication_analysis([raw])
    computed = analysis['metrics']['statistical_results']
    assert computed['records'][0]['n_observations'] == 4
    assert computed['records'][1]['n_observations'] == 3
    result = build_statistical_results([analysis])
    assert result['comparisons'][0]['improvement'] == pytest.approx(28/3)
    computed['comparisons'][0]['improvement'] = 10
    with pytest.raises(ValueError, match='Computed paired improvement contradicts'):
        build_statistical_results([analysis])
