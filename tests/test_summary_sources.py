import pytest

from research.analysis.presentation import _summary_records


def inputs(dataset, values):
    identity = dict(dataset=dataset, method='A', metric='accuracy', condition={}, x=None)
    record = dict(identity, origin='recomputed_observations', sampling_unit='seed')
    rows = [dict(identity, value=value, seed=i, source_locations=[{'run_id': run}])
            for i, (run, value) in enumerate(values)]
    return record, rows


def summary(record, run, value):
    return dict(record, source_locations=[{'run_id': run}], value=value, n=1, sd=None, policy=None)


def test_matching_uses_record_identity_and_summary_run_together():
    a, first = inputs('A', [('shared', 1), ('other', 3)])
    b, second = inputs('B', [('shared', 8)])
    summaries = [summary(a, 'shared', 1), summary(b, 'shared', 8), summary(a, 'other', 3)]
    rows = first + second
    assert _summary_records(summaries, [a, b], {}, rows) == [a, b]
    summaries[0]['value'] = 2
    with pytest.raises(ValueError, match='disagrees with its recomputed observations'):
        _summary_records(summaries, [a, b], {}, rows)


def test_a_run_on_another_record_cannot_authorize_an_overlap():
    a, first = inputs('A', [('one', 5)])
    b, second = inputs('B', [('two', 5)])
    with pytest.raises(ValueError, match='without a verifiable'):
        _summary_records([summary(a, 'two', 5)], [a, b], {}, first + second)


def test_one_observation_with_two_sources_counts_once():
    record, rows = inputs('A', [('one', 5)])
    item = summary(record, 'one', 5)
    item['source_locations'].append({'run_id': 'two'})
    rows[0]['source_locations'] = item['source_locations']
    assert _summary_records([item], [record], {}, rows) == [record]
