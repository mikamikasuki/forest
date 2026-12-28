import csv
import json

import pytest

from research.publication import assess_submission


def analysis_runs(tmp_path, metrics_by_run):
    runs = []
    for run_id, metrics in metrics_by_run.items():
        output = tmp_path / 'runs' / run_id
        output.mkdir(parents=True)
        attempt_id = f'{run_id}-attempt'
        (output / 'result.json').write_text(json.dumps({'status': 'completed', 'attempt_id': attempt_id}))
        runs.append({
            'id': run_id, 'kind': 'analysis', 'status': 'completed',
            'output_path': f'runs/{run_id}',
            'config': {'execution_attempt': {'id': attempt_id}},
            'metrics': {'observed_metrics': metrics},
        })
    return runs


@pytest.mark.parametrize(('analysis_ids', 'missing_independent_analysis'), [
    (['analysis-1'], True),
    (['analysis-1', 'analysis-1'], True),
    (['analysis-1', 'analysis-2'], False),
    (['analysis-1', 'analysis-1', 'analysis-2'], False),
    (['analysis-1', 'missing-run'], True),
])
def test_submission_requires_two_distinct_completed_analysis_runs(tmp_path, analysis_ids, missing_independent_analysis):
    matched = {'improvement': 0.1, 'ci_low': 0.01, 'ci_high': 0.2}
    runs = analysis_runs(tmp_path, {'analysis-1': matched, 'analysis-2': matched})
    manifest = {
        'analysis_run_ids': analysis_ids,
        'statistics': [{'analysis_run_id': 'analysis-1', 'effect': 0.1, 'ci_low': 0.01, 'ci_high': 0.2}],
    }

    audit = assess_submission(tmp_path, runs=runs, manifest=manifest)

    codes = {gap['code'] for gap in audit['gaps']}
    assert ('independent_analysis' in codes) == missing_independent_analysis
    assert 'statistics' not in codes
    assert 'unbound_statistics' not in codes


def test_contradictory_secondary_analysis_is_not_independent_recomputation(tmp_path):
    runs = analysis_runs(tmp_path, {
        'analysis-a': {'improvement': 0.1, 'ci_low': 0.01, 'ci_high': 0.2},
        'analysis-b': {'improvement': -0.1, 'ci_low': -0.2, 'ci_high': -0.01},
    })
    manifest = {
        'analysis_run_ids': ['analysis-a', 'analysis-b'],
        'statistics': [{'analysis_run_id': 'analysis-a', 'effect': 0.1, 'ci_low': 0.01, 'ci_high': 0.2}],
    }

    audit = assess_submission(tmp_path, runs=runs, manifest=manifest)

    codes = {gap['code'] for gap in audit['gaps']}
    assert 'statistics' in codes
    assert 'independent_analysis' in codes
    assert 'unbound_statistics' not in codes
    assert any(gap['code'] == 'statistics' and 'analysis-b reports' in gap['finding'] for gap in audit['gaps'])


def test_boolean_analysis_artifacts_do_not_become_bound_statistics(tmp_path):
    flagged = {'improvement': True, 'ci_low': False, 'ci_high': 2}
    runs = analysis_runs(tmp_path, {'analysis-a': flagged, 'analysis-b': dict(flagged)})
    manifest = {
        'analysis_run_ids': ['analysis-a', 'analysis-b'],
        'statistics': [{'analysis_run_id': 'analysis-a', 'effect': 1, 'ci_low': 0, 'ci_high': 2}],
    }

    audit = assess_submission(tmp_path, runs=runs, manifest=manifest)

    codes = {gap['code'] for gap in audit['gaps']}
    assert 'unbound_statistics' in codes
    assert any(gap['code'] == 'unbound_statistics'
               and 'actual finite number' in gap['finding'] for gap in audit['gaps'])


def test_numeric_string_analysis_artifacts_do_not_become_bound_statistics(tmp_path):
    textual = {'improvement': '0.1', 'ci_low': '0.01', 'ci_high': '0.2'}
    runs = analysis_runs(tmp_path, {'analysis-a': textual, 'analysis-b': dict(textual)})
    manifest = {
        'analysis_run_ids': ['analysis-a', 'analysis-b'],
        'statistics': [{'analysis_run_id': 'analysis-a', 'effect': 0.1, 'ci_low': 0.01, 'ci_high': 0.2}],
    }

    audit = assess_submission(tmp_path, runs=runs, manifest=manifest)

    codes = {gap['code'] for gap in audit['gaps']}
    assert 'unbound_statistics' in codes
    assert any(gap['code'] == 'unbound_statistics'
               and 'actual finite number' in gap['finding'] for gap in audit['gaps'])


def test_actual_integer_analysis_measurements_bind_declared_statistics(tmp_path):
    measured = {'improvement': 1, 'ci_low': 0, 'ci_high': 2}
    runs = analysis_runs(tmp_path, {'analysis-a': measured, 'analysis-b': dict(measured)})
    manifest = {
        'analysis_run_ids': ['analysis-a', 'analysis-b'],
        'statistics': [{'analysis_run_id': 'analysis-a', 'effect': 1, 'ci_low': 0, 'ci_high': 2}],
    }

    audit = assess_submission(tmp_path, runs=runs, manifest=manifest)

    codes = {gap['code'] for gap in audit['gaps']}
    assert 'unbound_statistics' not in codes
    assert 'independent_analysis' not in codes
    assert 'statistics' not in codes


def test_matched_reanalysis_control_satisfies_agreement(tmp_path):
    matched = {'improvement': 0.1, 'ci_low': 0.01, 'ci_high': 0.2}
    runs = analysis_runs(tmp_path, {'analysis-a': matched, 'analysis-b': matched})
    manifest = {
        'analysis_run_ids': ['analysis-a', 'analysis-b'],
        'statistics': [{'analysis_run_id': 'analysis-a', 'effect': 0.1, 'ci_low': 0.01, 'ci_high': 0.2}],
    }

    audit = assess_submission(tmp_path, runs=runs, manifest=manifest)

    codes = {gap['code'] for gap in audit['gaps']}
    assert 'independent_analysis' not in codes
    assert 'statistics' not in codes
    assert 'unbound_statistics' not in codes


def test_declared_distinct_analysis_scope_is_not_treated_as_contradiction(tmp_path):
    runs = analysis_runs(tmp_path, {
        'analysis-a': {'improvement': 0.1, 'ci_low': 0.01, 'ci_high': 0.2},
        'analysis-b': {'calibration_error': 0.03},
    })
    manifest = {
        'analysis_run_ids': ['analysis-a', 'analysis-b'],
        'statistics': [{'analysis_run_id': 'analysis-a', 'effect': 0.1, 'ci_low': 0.01, 'ci_high': 0.2}],
        'analysis_assessments': [{
            'analysis_run_id': 'analysis-a', 'secondary_analysis_run_id': 'analysis-b',
            'relation': 'distinct_scope', 'scope': 'analysis-b measures calibration, not the primary effect',
        }],
    }

    audit = assess_submission(tmp_path, runs=runs, manifest=manifest)

    codes = {gap['code'] for gap in audit['gaps']}
    assert 'statistics' not in codes
    assert 'unbound_statistics' not in codes
    assert any(gap['code'] == 'independent_analysis' and 'intentional separate scope' in gap['finding']
               and 'analysis-b' in gap['finding'] for gap in audit['gaps'])


def _assess_statistic(tmp_path, metrics, **statistic):
    runs = analysis_runs(tmp_path, {'analysis-a': metrics, 'analysis-b': dict(metrics)})
    manifest = {
        'analysis_run_ids': ['analysis-a', 'analysis-b'],
        'statistics': [{'analysis_run_id': 'analysis-a', **statistic}],
    }
    return assess_submission(tmp_path, runs=runs, manifest=manifest)


def _statistic_codes(audit):
    return {gap['code'] for gap in audit['gaps']}


@pytest.mark.parametrize(('metrics', 'pointers', 'declared'), [
    pytest.param(
        {'score': 0.2},
        {'effect': '/score', 'ci_low': '/score', 'ci_high': '/score'},
        (0.2, 0.2, 0.2),
        id='one-scalar',
    ),
    pytest.param(
        {'effect': 0.4, 'bound': 0.2},
        {'effect': '/effect', 'ci_low': '/bound', 'ci_high': '/bound'},
        (0.4, 0.2, 0.2),
        id='ci-endpoints-alias',
    ),
    pytest.param(
        {'shared': 0.2, 'upper': 0.5},
        {'effect': '/shared', 'ci_low': '/shared', 'ci_high': '/upper'},
        (0.2, 0.2, 0.5),
        id='effect-aliases-ci-low',
    ),
    pytest.param(
        {'lower': 0.1, 'shared': 0.4},
        {'effect': '/shared', 'ci_low': '/lower', 'ci_high': '/shared'},
        (0.4, 0.1, 0.4),
        id='effect-aliases-ci-high',
    ),
    pytest.param(
        {'score': 0.2},
        {'effect': '/score', 'ci_low': '/score/', 'ci_high': 'score'},
        (0.2, 0.2, 0.2),
        id='normalized-path',
    ),
    pytest.param(
        {'score': 0.2},
        {'effect': '/score//', 'ci_low': 'score', 'ci_high': '/score/'},
        (0.2, 0.2, 0.2),
        id='trailing-slashes',
    ),
    pytest.param(
        {'score': 0.5, 'vals': [0.2, 0.9]},
        {'effect': '/score', 'ci_low': '/vals/0', 'ci_high': '/vals/00'},
        (0.5, 0.2, 0.2),
        id='array-index-alias',
    ),
    pytest.param(
        {'vals': [0.2, 0.9]},
        {'effect': '/vals/+0', 'ci_low': '/vals/-1', 'ci_high': '/vals/1'},
        (0.2, 0.9, 0.9),
        id='negative-index-alias',
    ),
    pytest.param(
        {'a~b': 0.2, 'delta': 0.5},
        {'effect': '/delta', 'ci_low': '/a~0b', 'ci_high': '/a~b'},
        (0.5, 0.2, 0.2),
        id='tilde-escape-alias',
    ),
])
def test_aliased_statistic_pointers_are_unbound(tmp_path, metrics, pointers, declared):
    effect, low, high = declared
    audit = _assess_statistic(
        tmp_path, metrics, effect=effect, ci_low=low, ci_high=high, pointers=pointers,
    )

    codes = _statistic_codes(audit)
    assert 'unbound_statistics' in codes
    assert 'statistics' not in codes
    assert 'independent_analysis' not in codes
    assert any(gap['code'] == 'unbound_statistics' and 'distinct metric fields' in gap['finding']
               for gap in audit['gaps'])


@pytest.mark.parametrize(('metrics', 'pointers', 'declared'), [
    pytest.param(
        {'improvement': 0.2, 'ci_low': 0.2, 'ci_high': 0.2},
        None,
        (0.2, 0.2, 0.2),
        id='zero-width-default-fields',
    ),
    pytest.param(
        {'delta': 0.1, 'lower': 0.01, 'upper': 0.2},
        {'effect': '/delta', 'ci_low': '/lower', 'ci_high': '/upper'},
        (0.1, 0.01, 0.2),
        id='custom-pointers',
    ),
    pytest.param(
        {'0': 0.2, '00': 0.2, '000': 0.2},
        {'effect': '/0', 'ci_low': '/00', 'ci_high': '/000'},
        (0.2, 0.2, 0.2),
        id='distinct-numeric-dict-keys',
    ),
    pytest.param(
        {'vals': [0.2, 0.2, 0.2]},
        {'effect': '/vals/0', 'ci_low': '/vals/1', 'ci_high': '/vals/2'},
        (0.2, 0.2, 0.2),
        id='distinct-array-indexes',
    ),
    pytest.param(
        {'a/b': 0.1, 'a~b': 0.2, 'plain': 0.4},
        {'effect': '/a~1b', 'ci_low': '/a~0b', 'ci_high': '/plain'},
        (0.1, 0.2, 0.4),
        id='escaped-pointers-stay-distinct',
    ),
    pytest.param(
        {'c': 0.4, 'a': {'b': 0.1, '': {'b': 0.2}}},
        {'effect': '/c', 'ci_low': '/a/b', 'ci_high': '/a//b'},
        (0.4, 0.1, 0.2),
        id='internal-empty-segment',
    ),
])
def test_distinct_statistic_fields_stay_bound(tmp_path, metrics, pointers, declared):
    effect, low, high = declared
    statistic = {'effect': effect, 'ci_low': low, 'ci_high': high}
    if pointers is not None:
        statistic['pointers'] = pointers
    audit = _assess_statistic(tmp_path, metrics, **statistic)

    codes = _statistic_codes(audit)
    assert 'unbound_statistics' not in codes
    assert 'statistics' not in codes
    assert 'independent_analysis' not in codes


def test_non_string_statistic_pointer_is_unbound(tmp_path):
    metrics = {'improvement': 0.1, 'ci_low': 0.01, 'ci_high': 0.2}
    audit = _assess_statistic(
        tmp_path, metrics, effect=0.1, ci_low=0.01, ci_high=0.2,
        pointers={'effect': '/improvement', 'ci_low': None, 'ci_high': '/ci_high'},
    )

    codes = _statistic_codes(audit)
    assert 'unbound_statistics' in codes
    assert any(gap['code'] == 'unbound_statistics' and 'pointers must be strings' in gap['finding']
               for gap in audit['gaps'])


def _measured_cell_fixture(tmp_path, unit_ids):
    output = tmp_path / 'runs' / 'exp-1'
    workspace = output / 'workspace'
    workspace.mkdir(parents=True)
    attempt_id = 'exp-1-attempt'
    (output / 'result.json').write_text(json.dumps({'status': 'completed', 'attempt_id': attempt_id}))
    rows = ['dataset,method,seed,study,unit_id,score']
    for method, score in (('A', '0.9'), ('B', '0.1')):
        for uid in unit_ids:
            rows.append(f'D,{method},1,S,{uid},{score}')
    (workspace / 'raw.csv').write_text('\n'.join(rows) + '\n')
    runs = [{
        'id': 'exp-1', 'kind': 'experiment', 'status': 'completed',
        'output_path': 'runs/exp-1',
        'config': {'execution_attempt': {'id': attempt_id}},
        'metrics': {},
    }]
    manifest = {
        'datasets': [{'id': 'D', 'sample_size': len(unit_ids)}],
        'baselines': [{'id': 'B'}],
        'candidate': 'A',
        'seeds': [1],
        'studies': [{'id': 'S', 'argumentative_duty': 'effectiveness'}],
        'measured_cells': [
            {'dataset': 'D', 'method': method, 'seed': 1, 'study': 'S', 'run_id': 'exp-1', 'raw_path': 'raw.csv'}
            for method in ('A', 'B')
        ],
    }
    return runs, manifest


def effectiveness_fixture(tmp_path, *, candidate='A', baselines=('A',), ablations=()):
    workspace = tmp_path / 'runs' / 'measure' / 'workspace'
    workspace.mkdir(parents=True)
    rows = [
        {'dataset': 'D', 'method': candidate, 'seed': 1, 'study': 'S', 'unit_id': unit, 'score': unit}
        for unit in (1, 2)
    ]
    with (workspace / 'observations.csv').open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    (workspace.parent / 'result.json').write_text(json.dumps({'status': 'completed'}))
    runs = [{'id': 'measure', 'kind': 'experiment', 'status': 'completed', 'output_path': 'runs/measure'}]
    manifest = {
        'target_venue': 'Fixture venue',
        'central_claim': 'Fixture method comparison',
        'candidate': candidate,
        'datasets': [{'id': 'D', 'source': 'fixture', 'split_policy': 'held out', 'sample_size': 2}],
        'baselines': [{'id': name, 'source': 'fixture', 'fair_budget': 'matched'} for name in baselines],
        'ablations': [{'id': name, 'mechanism': 'declared removal'} for name in ablations],
        'seeds': [1],
        'studies': [{'id': 'S', 'argumentative_duty': 'effectiveness'}],
        'measured_cells': [{
            'dataset': 'D', 'method': candidate, 'seed': 1, 'study': 'S',
            'run_id': 'measure', 'raw_path': 'observations.csv',
        }],
    }
    return runs, manifest


@pytest.mark.parametrize('blank_id', ['', '   '])
def test_blank_observation_identity_is_rejected(tmp_path, blank_id):
    runs, manifest = _measured_cell_fixture(tmp_path, [blank_id, 's2'])
    audit = assess_submission(tmp_path, runs=runs, manifest=manifest)
    assert any(gap['code'] == 'unmeasured_cell' for gap in audit['gaps'])
    assert audit['counts']['measured_cells'] == 0


def test_zero_and_padded_observation_identities_are_preserved(tmp_path):
    runs, manifest = _measured_cell_fixture(tmp_path, ['0', '001'])
    audit = assess_submission(tmp_path, runs=runs, manifest=manifest)
    assert not any(gap['code'] == 'unmeasured_cell' for gap in audit['gaps'])
    assert audit['counts']['measured_cells'] == 2


def test_candidate_cannot_be_its_own_declared_baseline(tmp_path):
    runs, manifest = effectiveness_fixture(tmp_path, candidate='A', baselines=('A',))

    audit = assess_submission(tmp_path, runs=runs, manifest=manifest)

    codes = {gap['code'] for gap in audit['gaps']}
    assert not audit['ready']
    assert 'invalid_baselines' in codes
    assert audit['counts']['baselines'] == 0
    assert audit['counts']['measured_cells'] == 1


def test_distinct_baseline_requires_the_missing_candidate_comparison_cell(tmp_path):
    runs, manifest = effectiveness_fixture(tmp_path, candidate='A', baselines=('B',))

    audit = assess_submission(tmp_path, runs=runs, manifest=manifest)

    codes = {gap['code'] for gap in audit['gaps']}
    assert 'invalid_baselines' not in codes
    assert 'incomplete_matrix' in codes
    assert audit['counts']['required_cells'] == 2
    assert audit['counts']['measured_cells'] == 1
    assert audit['counts']['remaining_cells'] == 1


@pytest.mark.parametrize('ablations', [('A',), ('B',), ('A', 'no_component')])
def test_ablation_ids_cannot_reuse_candidate_or_baseline_identities(tmp_path, ablations):
    runs, manifest = effectiveness_fixture(tmp_path, candidate='A', baselines=('B',), ablations=ablations)

    audit = assess_submission(tmp_path, runs=runs, manifest=manifest)

    codes = {gap['code'] for gap in audit['gaps']}
    assert 'invalid_ablations' in codes
    assert audit['counts']['ablations'] == len([name for name in ablations if name not in ('A', 'B')])
