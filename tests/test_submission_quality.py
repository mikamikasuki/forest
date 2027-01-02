import csv
import json
import math
from statistics import median

import pytest

from research.publication import assess_submission, publication_profile
from tests.test_compiled_manuscript_audit import readiness_inputs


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


@pytest.mark.parametrize(('index', 'unbound'), [('2', False), ('-1', True), ('02', True), ('+2', True)])
def test_submission_requires_canonical_array_indices(tmp_path, index, unbound):
    runs = analysis_runs(tmp_path, {name: {'values': [0.1, 0.01, 0.2]} for name in ('a', 'b')})
    statistic = {
        'analysis_run_id': 'a', 'effect': 0.1, 'ci_low': 0.01, 'ci_high': 0.2,
        'pointers': {'effect': '/values/0', 'ci_low': '/values/1', 'ci_high': f'/values/{index}'},
    }
    audit = assess_submission(tmp_path, runs=runs, manifest={
        'analysis_run_ids': ['a', 'b'], 'statistics': [statistic],
    })
    assert any(gap['code'] == 'unbound_statistics' for gap in audit['gaps']) is unbound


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


def _conflicting_measured_cells_fixture(tmp_path):
    runs = []
    for name, rows in (
        ('short', ['D,A,1,S,u1,0.9', 'D,B,1,S,u1,0.1']),
        ('complete', ['D,A,1,S,u1,0.1', 'D,A,1,S,u2,0.1', 'D,B,1,S,u1,0.1', 'D,B,1,S,u2,0.1']),
    ):
        output = tmp_path / 'runs' / name
        workspace = output / 'workspace'
        workspace.mkdir(parents=True)
        attempt_id = name + '-attempt'
        (output / 'result.json').write_text(json.dumps({'status': 'completed', 'attempt_id': attempt_id}))
        (workspace / 'raw.csv').write_text('dataset,method,seed,study,unit_id,score\n' + '\n'.join(rows) + '\n')
        runs.append({
            'id': name, 'kind': 'experiment', 'status': 'completed',
            'output_path': 'runs/' + name, 'config': {'execution_attempt': {'id': attempt_id}},
            'metrics': {},
        })
    manifest = {
        'datasets': [{'id': 'D', 'sample_size': 2}],
        'baselines': [{'id': 'B'}],
        'candidate': 'A',
        'seeds': [1],
        'studies': [{'id': 'S', 'argumentative_duty': 'effectiveness'}],
        'measured_cells': [
            {'dataset': 'D', 'method': 'A', 'seed': 1, 'study': 'S', 'run_id': name, 'raw_path': 'raw.csv'}
            for name in ('short', 'complete')
        ],
    }
    return runs, manifest


def test_conflicting_duplicate_measured_cells_are_rejected_order_independently(tmp_path):
    forward_runs, forward_manifest = _conflicting_measured_cells_fixture(tmp_path / 'forward')
    reverse_runs, reverse_manifest = _conflicting_measured_cells_fixture(tmp_path / 'reverse')
    reverse_manifest['measured_cells'].reverse()

    forward = assess_submission(tmp_path / 'forward', runs=forward_runs, manifest=forward_manifest)
    reverse = assess_submission(tmp_path / 'reverse', runs=reverse_runs, manifest=reverse_manifest)

    forward_codes = sorted(gap['code'] for gap in forward['gaps'])
    reverse_codes = sorted(gap['code'] for gap in reverse['gaps'])
    assert forward_codes == reverse_codes
    assert 'ambiguous_measured_cell' in forward_codes
    assert 'insufficient_real_data' not in forward_codes
    assert forward['counts']['measured_cells'] == reverse['counts']['measured_cells'] == 1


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


@pytest.mark.parametrize(('scores', 'measured'), [
    ([True, True], 0), ([False, False], 0), ([0, True], 0),
    ([0, 1], 1), ([0.0, 1.0], 1),
])
def test_raw_json_boolean_outcomes_are_not_numeric_observations(tmp_path, scores, measured):
    runs, manifest = effectiveness_fixture(tmp_path, baselines=('B',))
    raw = tmp_path / 'runs/measure/workspace/observations.json'
    raw.write_text(json.dumps([
        {'dataset': 'D', 'method': 'A', 'seed': 1, 'study': 'S', 'unit_id': unit, 'score': score}
        for unit, score in enumerate(scores, 1)
    ]))
    manifest['measured_cells'][0]['raw_path'] = raw.name

    audit = assess_submission(tmp_path, runs=runs, manifest=manifest)

    assert audit['counts']['measured_cells'] == measured
    assert any(gap['code'] == 'unmeasured_cell' for gap in audit['gaps']) == (measured == 0)


def test_raw_json_boolean_flags_do_not_discard_real_numeric_observations(tmp_path):
    runs, manifest = effectiveness_fixture(tmp_path, baselines=('B',))
    raw = tmp_path / 'runs/measure/workspace/observations.json'
    raw.write_text(json.dumps([
        {'dataset': 'D', 'method': 'A', 'seed': 1, 'study': 'S',
         'unit_id': unit, 'flag': True, 'score': score}
        for unit, score in enumerate([0, 1], 1)
    ]))
    manifest['measured_cells'][0]['raw_path'] = raw.name

    audit = assess_submission(tmp_path, runs=runs, manifest=manifest)

    assert audit['counts']['measured_cells'] == 1
    assert not any(gap['code'] == 'unmeasured_cell' for gap in audit['gaps'])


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


def _alias_reports(audit):
    reports = []
    for gap in audit['gaps']:
        if gap['code'] != 'duplicate_peer_alias':
            continue
        assert gap['next_role'] == 'Benchmark Curator'
        aliases, rest = gap['finding'].split(' duplicate comparable paper ')
        representative, note = rest.split('; ', 1)
        assert note == 'aliases of one publication count once.'
        reports.append((
            [part.strip() for part in aliases.split(',')],
            representative.strip(),
        ))
    return reports


def _set_identity(source, *, doi=None, arxiv_id=None, url=None, proceedings_url=None, title=None):
    data = source['data']
    if url is not None and data.get('url') != url:
        data['acceptance_url'] = data.get('acceptance_url') or data['url']
        data['url'] = url
    if doi is not None:
        data['doi'] = doi
    if arxiv_id is not None:
        data['arxiv_id'] = arxiv_id
    if proceedings_url is not None:
        data['proceedings_url'] = proceedings_url
    if title is not None:
        data['title'] = title


def test_duplicate_doi_aliases_count_as_one_publication(tmp_path):
    sources, _runs, manifest = readiness_inputs(tmp_path)
    forms = [
        '10.5555/synthetic-paper',
        ' 10.5555/Synthetic-Paper ',
        'doi:10.5555/synthetic-paper',
        'DOI: 10.5555/synthetic-paper.',
        'https://doi.org/10.5555/synthetic-paper',
        'http://dx.doi.org/10.5555/SYNTHETIC-PAPER.',
        'https://dx.doi.org/10.5555/synthetic-paper/',
    ]
    for index, source in enumerate(sources):
        _set_identity(source, title=f'Distinct title {index}')
        if index == 7:
            _set_identity(source, proceedings_url='https://doi.org/10.5555/Synthetic-Paper.')
        else:
            _set_identity(source, doi=forms[index % len(forms)])

    audit = assess_submission(tmp_path, sources=sources, manifest=manifest)

    assert audit['counts']['accepted_papers'] == 1
    assert not audit['ready']
    assert any(gap['code'] == 'accepted_corpus' and 'Only 1 usable' in gap['finding'] for gap in audit['gaps'])
    assert not any(gap['code'] == 'unverified_peer' for gap in audit['gaps'])
    assert _alias_reports(audit) == [(
        [f'fixture-peer-{index}' for index in range(1, 15)],
        'fixture-peer-0',
    )]


def test_duplicate_proceedings_urls_count_as_one_publication(tmp_path):
    sources, _runs, manifest = readiness_inputs(tmp_path)
    peers = manifest['comparable_papers']
    variants = [
        'https://proceedings.mlr.press/v1/fixture0.html',
        'https://proceedings.mlr.press/v1/fixture0.html/',
        'https://proceedings.mlr.press:443/v1/fixture0.html',
        'https://proceedings.mlr.press/v1/fixture0.html#results',
    ]
    for index, url in enumerate(variants):
        _set_identity(sources[index], title=f'URL title {index}', url=url)
        peers[index]['acceptance_url'] = url
    _set_identity(
        sources[4],
        title='URL title 4',
        proceedings_url='http://www.Proceedings.MLR.Press:80/v1/fixture0.html#section',
    )

    audit = assess_submission(tmp_path, sources=sources, manifest=manifest)

    assert audit['counts']['accepted_papers'] == 11
    assert any(gap['code'] == 'accepted_corpus' and 'Only 11 usable' in gap['finding'] for gap in audit['gaps'])
    assert not any(gap['code'] == 'unverified_peer' for gap in audit['gaps'])
    assert _alias_reports(audit) == [(
        [f'fixture-peer-{index}' for index in range(1, 5)],
        'fixture-peer-0',
    )]


def test_duplicate_arxiv_ids_count_as_one_publication(tmp_path):
    sources, _runs, manifest = readiness_inputs(tmp_path)
    modern = [
        ('arxiv_id', '2401.00001v2'),
        ('arxiv_id', '2401.00001'),
        ('arxiv_id', '2401.00001v3.pdf'),
        ('url', 'https://arxiv.org/pdf/2401.00001v3.pdf'),
        ('url', 'https://arxiv.org/abs/2401.00001'),
        ('url', 'https://export.arxiv.org/abs/2401.00001v1'),
        ('url', 'https://arxiv.org/html/2401.00001'),
        ('doi', '10.48550/arXiv.2401.00001'),
        ('doi', 'https://doi.org/10.48550/arxiv.2401.00001v2'),
    ]
    old = [
        ('arxiv_id', 'cs/9901001v2'),
        ('url', 'https://arxiv.org/pdf/CS/9901001.pdf'),
        ('doi', '10.48550/arXiv.cs/9901001'),
    ]
    for index, (field, value) in enumerate([*modern, *old]):
        _set_identity(sources[index], title=f'arXiv title {index}', **{field: value})

    audit = assess_submission(tmp_path, sources=sources, manifest=manifest)

    assert audit['counts']['accepted_papers'] == 5
    assert any(gap['code'] == 'accepted_corpus' and 'Only 5 usable' in gap['finding'] for gap in audit['gaps'])
    assert not any(gap['code'] == 'unverified_peer' for gap in audit['gaps'])
    assert _alias_reports(audit) == [
        ([f'fixture-peer-{index}' for index in range(1, 9)], 'fixture-peer-0'),
        (['fixture-peer-10', 'fixture-peer-11'], 'fixture-peer-9'),
    ]


def test_transitive_identifier_chain_is_one_publication(tmp_path):
    sources, _runs, manifest = readiness_inputs(tmp_path)
    peers = manifest['comparable_papers']
    shared = 'https://proceedings.mlr.press/v99/chain.html'
    _set_identity(sources[0], title='Alpha record', doi='10.5555/chain-paper')
    _set_identity(sources[1], title='Beta record', doi='doi: 10.5555/CHAIN-PAPER.', url=shared)
    peers[1]['acceptance_url'] = shared
    _set_identity(sources[2], title='Gamma record', url=shared + '/')
    peers[2]['acceptance_url'] = shared + '/'

    audit = assess_submission(tmp_path, sources=sources, manifest=manifest)

    assert audit['counts']['accepted_papers'] == 13
    assert any(gap['code'] == 'accepted_corpus' and 'Only 13 usable' in gap['finding'] for gap in audit['gaps'])
    assert _alias_reports(audit) == [(
        ['fixture-peer-1', 'fixture-peer-2'],
        'fixture-peer-0',
    )]


def test_identical_titles_with_different_identifiers_stay_distinct(tmp_path):
    sources, _runs, manifest = readiness_inputs(tmp_path)
    for index, source in enumerate(sources):
        _set_identity(source, title='Shared Title', doi=f'10.5555/distinct-{index}')

    audit = assess_submission(tmp_path, sources=sources, manifest=manifest)

    assert audit['counts']['accepted_papers'] == 15
    assert _alias_reports(audit) == []
    assert not any(gap['code'] == 'duplicate_peer_alias' for gap in audit['gaps'])


def test_distinct_proceedings_records_are_not_aliases(tmp_path):
    sources, _runs, manifest = readiness_inputs(tmp_path)

    audit = assess_submission(tmp_path, sources=sources, manifest=manifest)

    assert audit['counts']['accepted_papers'] == 15
    assert _alias_reports(audit) == []


def test_openreview_query_keeps_forum_records_distinct(tmp_path):
    def decision(sid, url, **identity):
        detail = {'finding': 'Synthetic finding', 'passage_ids': ['m']}
        source = {'id': sid, 'data': {
            'url': url, 'read_scope': 'full_text', 'title': 'Shared decision title',
            'passages': [
                {'id': 'd', 'page': 1, 'text': 'Decision: Accept (poster)'},
                {'id': 'm', 'page': 1, 'text': 'Synthetic full text for the audit fixture.'},
            ],
        }}
        _set_identity(source, **identity)
        peer = {
            'source_id': sid, 'acceptance_url': url, 'acceptance_kind': 'official_decision',
            'acceptance_passage_id': 'd',
            **dict.fromkeys(('relevance', 'experiment_design', 'figures', 'tables', 'adopted_changes'), detail),
            'scale': dict.fromkeys(('datasets', 'baselines', 'seeds', 'independent_units'), 1),
        }
        return source, peer

    paper_a = 'https://openreview.net/forum?id=paperA'
    paper_b = 'https://openreview.net/forum?id=paperB'
    pairs = [
        decision('forum-a', paper_a),
        decision('forum-a-fragment', paper_a + '#comments'),
        decision('forum-a-port', 'https://openreview.net:443/forum?id=paperA'),
        decision('forum-b', paper_b),
    ]
    linked_url = 'https://proceedings.mlr.press/v1/forum-link.html'
    linked, linked_peer = decision('forum-a-www', linked_url)
    # A proceedings record whose only shared identity is the normalized forum URL.
    linked['data'] = {
        'url': 'http://www.OpenReview.net/forum?id=paperA',
        'acceptance_url': linked_url,
        'read_scope': 'full_text',
        'title': 'Shared decision title',
        'passages': [{'id': 'm', 'page': 1, 'text': 'Synthetic full text for the audit fixture.'}],
    }
    linked_peer['acceptance_kind'] = 'official_proceedings'
    linked_peer.pop('acceptance_passage_id')
    pairs.append((linked, linked_peer))
    sources, peers = zip(*pairs)

    audit = assess_submission(tmp_path, sources=list(sources), manifest={'comparable_papers': list(peers)})

    assert audit['counts']['accepted_papers'] == 2
    assert _alias_reports(audit) == [(
        ['forum-a-fragment', 'forum-a-port', 'forum-a-www'],
        'forum-a',
    )]


def test_aliases_do_not_inflate_peer_scale_or_length_targets(tmp_path):
    profile = publication_profile()
    detail = {'finding': 'Fixture finding', 'passage_ids': ['excerpt']}
    comparability = {'datasets': True, 'baselines': True, 'seeds': True, 'independent_units': True}
    specs = [
        ('paper-a', '10.5555/paper-a', 4, 6, 6, 3, 1, 10),
        ('paper-b', '10.5555/paper-b', 8, 10, 12, 9, 2, 10),
        ('paper-c', '10.5555/paper-c', 40, 50, 60, 90, 5, 20),
        ('alias-c1', ' 10.5555/PAPER-C ', 40, 50, 60, 90, 5, 20),
        ('alias-c2', 'https://doi.org/10.5555/paper-c.', 40, 50, 60, 90, 5, 20),
    ]
    sources, peers = [], []
    for sid, doi, datasets, baselines, seeds, units, pages, words in specs:
        passages = [{
            'id': 'excerpt' if page == 1 else f'page-{page}',
            'page': page,
            'text': ' '.join(['word'] * words),
        } for page in range(1, pages + 1)]
        url = f'https://proceedings.mlr.press/v1/{sid}.html'
        sources.append({'id': sid, 'data': {
            'doi': doi, 'url': url, 'title': 'Shared scale title', 'read_scope': 'full_text', 'passages': passages,
        }})
        peers.append({
            'source_id': sid, 'acceptance_url': url, 'acceptance_kind': 'official_proceedings',
            **dict.fromkeys(('relevance', 'experiment_design', 'figures', 'tables', 'adopted_changes'), detail),
            'scale': {
                'datasets': datasets, 'baselines': baselines, 'seeds': seeds,
                'independent_units': units, 'unit_type': 'trial',
            },
            'scale_comparability': dict(comparability),
        })

    def targets_for(selected):
        chosen_sources = [sources[index] for index in selected]
        chosen_peers = [peers[index] for index in selected]
        return assess_submission(tmp_path, sources=chosen_sources, manifest={
            'statistical_unit': 'trial', 'comparable_papers': chosen_peers,
        })

    aliased = targets_for(range(5))
    distinct = targets_for(range(3))
    inflated = {
        'datasets': max(profile['datasets'], math.ceil(median([4, 8, 40, 40, 40]))),
        'baselines': max(profile['baselines'], math.ceil(median([6, 10, 50, 50, 50]))),
        'seeds': max(profile['seeds'], math.ceil(median([6, 12, 60, 60, 60]))),
        'independent_units': math.ceil(median([3, 9, 90, 90, 90])),
        'main_pages': math.ceil(median([1, 2, 5, 5, 5])),
        'main_words': math.ceil(median([10, 20, 100, 100, 100])),
    }
    expected = {
        'datasets': max(profile['datasets'], math.ceil(median([4, 8, 40]))),
        'baselines': max(profile['baselines'], math.ceil(median([6, 10, 50]))),
        'seeds': max(profile['seeds'], math.ceil(median([6, 12, 60]))),
        'independent_units': math.ceil(median([3, 9, 90])),
        'main_pages': math.ceil(median([1, 2, 5])),
        'main_words': math.ceil(median([10, 20, 100])),
    }

    assert aliased['counts']['accepted_papers'] == distinct['counts']['accepted_papers'] == 3
    assert aliased['targets'] == distinct['targets']
    assert aliased['comparable_scale_counts'] == distinct['comparable_scale_counts'] == {
        'datasets': 3, 'baselines': 3, 'seeds': 3, 'independent_units': 3,
    }
    assert {key: aliased['targets'][key] for key in expected} == expected
    assert expected != inflated
    assert _alias_reports(aliased) == [(['alias-c1', 'alias-c2'], 'paper-c')]


@pytest.mark.parametrize('malformed', ['https://example.org:abc/x', 'https://example.org:99999/x', 'https://[bad/x'])
def test_malformed_stored_url_does_not_break_the_corpus_audit(tmp_path, malformed):
    sources, _runs, manifest = readiness_inputs(tmp_path)
    sources[0]['data']['proceedings_url'] = malformed

    audit = assess_submission(tmp_path, sources=sources, manifest=manifest)

    assert audit['counts']['accepted_papers'] == 15
    assert _alias_reports(audit) == []


def test_repeated_source_id_stays_unverified_rather_than_an_alias(tmp_path):
    sources, _runs, manifest = readiness_inputs(tmp_path)
    manifest['comparable_papers'].append(dict(manifest['comparable_papers'][0]))

    audit = assess_submission(tmp_path, sources=sources, manifest=manifest)

    assert audit['counts']['accepted_papers'] == 15
    assert _alias_reports(audit) == []
    assert any(gap['code'] == 'unverified_peer' and 'fixture-peer-0' in gap['finding'] for gap in audit['gaps'])
