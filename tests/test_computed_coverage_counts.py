"""Count-only upstream coverage gaps cannot be filled by unrelated records."""
from copy import deepcopy

import pytest

from research.analysis.presentation import build_statistical_results
from tests.test_statistical_results import explicit, observations, publication_analysis


def _artifact(method='A', *, run_id='analysis', **options):
    result = publication_analysis([explicit(observations([2, 5, 11], method=method), **options)])
    result['id'] = run_id
    return result


def _coverage(artifact):
    return artifact['metrics']['statistical_results']['coverage']


@pytest.mark.parametrize('complete', [True, False])
@pytest.mark.parametrize('other', [None, 'A', 'B'])
def test_unexplained_expected_count_remains_incomplete(complete, other):
    source = _artifact()
    original = _coverage(source)
    original.update(expected_count=2, complete=complete)
    runs = [source]
    if other:
        runs.append(_artifact(other, run_id='other'))
    before = deepcopy(runs)
    coverage = build_statistical_results(runs)['coverage']
    assert coverage['expected_count'] == 2
    assert coverage['observed_count'] == (2 if other == 'B' else 1)
    assert not coverage['complete']
    assert coverage['unverified_upstream']
    assert coverage['missing'] == []
    assert runs == before


@pytest.mark.parametrize('fill', [None, 'A', 'B', 'C'])
@pytest.mark.parametrize('computed', [False, True])
def test_identified_missing_record_can_be_filled(fill, computed):
    source = _artifact(design={'methods': ['A', 'B']})
    assert not _coverage(source)['complete']
    runs = [source]
    if fill:
        runs.append(_artifact(fill, run_id='fill') if computed else
                    explicit(observations([2, 5, 11], method=fill), run_id='fill'))
    coverage = build_statistical_results(runs)['coverage']
    assert coverage['complete'] == (fill == 'B')
    assert not coverage.get('unverified_upstream', False)
    assert any(row['method'] == 'B' for row in coverage['missing']) == (fill != 'B')


def test_distinct_missing_identity_cannot_explain_two_gap_counts():
    source = _artifact(design={'methods': ['A', 'B']})
    original = _coverage(source)
    original['expected_count'] = 3
    original['missing'].append(deepcopy(original['missing'][0]))
    runs = [source, _artifact('B', run_id='correct'), _artifact('C', run_id='unrelated')]
    coverage = build_statistical_results(runs)['coverage']
    assert coverage['expected_count'] == coverage['observed_count'] == 3
    assert coverage['missing'] == []
    assert not coverage['complete']
    assert coverage['unverified_upstream']


@pytest.mark.parametrize('method', ['A', 'B'])
def test_valid_complete_sources_can_merge_or_overlap(method):
    runs = [_artifact(), _artifact(method, run_id='other')]
    coverage = build_statistical_results(runs)['coverage']
    assert coverage['complete']
    assert coverage['expected_count'] == coverage['observed_count'] == (1 if method == 'A' else 2)
    assert not coverage.get('unverified_upstream', False)


def test_valid_independent_conditions_keep_scope():
    first = _artifact(condition={'split': 'first'})
    second = _artifact(run_id='other', condition={'split': 'second'})
    coverage = build_statistical_results([first, second])['coverage']
    assert coverage['complete']
    assert coverage['expected_count'] == coverage['observed_count'] == 2
    assert not coverage.get('unverified_upstream', False)


def test_reimport_preserves_unexplained_gap_after_resolving_other_identity():
    source = _artifact(design={'methods': ['A', 'B']})
    _coverage(source)['expected_count'] = 3
    first = publication_analysis([source, _artifact('C', run_id='other')])
    first['id'] = 'first-composition'
    coverage = build_statistical_results([first, _artifact('B', run_id='fill')])['coverage']
    assert coverage['expected_count'] == coverage['observed_count'] == 3
    assert coverage['missing'] == []
    assert not coverage['complete']
    assert coverage['unverified_upstream']
