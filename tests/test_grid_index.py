import pytest

from research.analysis.presentation import _coverage


def coverage(design, pairs):
    record = dict(dataset='D', method='M', metric='accuracy', condition={}, x=None)
    rows = [dict(record, seed=s, unit_id=u) for s, u in pairs]
    return _coverage([(None, {'design': design}, None, None)], rows, [record])


@pytest.mark.parametrize('axis', ['seeds', 'units'])
def test_projected_grid_ignores_only_undeclared_axis(axis):
    pairs = [(1, 'a'), ('1', 'b'), (True, 'a')]
    if axis == 'units':
        pairs = [(u, s) for s, u in pairs]
    result = coverage({axis: [1, '1', 1, 2]}, pairs)
    key = 'seed' if axis == 'seeds' else 'unit_id'
    assert [row[key] for row in result['missing']] == [2]
    assert [row[key] for row in result['unexpected']] == [True]
    assert not result['complete']


def test_joint_grid_preserves_pairs_and_declaration_order():
    result = coverage({'seeds': [2, 1], 'units': ['b', 'a']}, [(1, 'a'), (2, 'b')])
    assert [(r['seed'], r['unit_id']) for r in result['missing']] == [(2, 'a'), (1, 'b')]


def test_grid_with_null_selectors_preserves_wildcard_behavior():
    result = coverage({'seeds': [None, 1], 'units': [None, 'a']}, [(1, 'a'), (1, None)])
    assert result['complete']
