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
