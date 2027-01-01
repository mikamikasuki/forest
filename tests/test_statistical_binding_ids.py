"""Statistical consumers must not silently overwrite duplicate source IDs."""
from copy import deepcopy
from pathlib import Path

import pytest

from research.figures.render import render_figure
from research.figures.statistical import validate_statistical_data
from research.paper.tables import materialize_statistical_tables
from tests.test_statistical_presentation import measured_evidence, plot_data
from tests.test_statistical_tables import calculated_evidence, table_draft


def _duplicate(bindings, reference, position, change):
    original = next(item for item in bindings if item['id'] == reference)
    extra = deepcopy(original)
    if change == 'value':
        extra['value'] = 999
    elif change == 'provenance':
        extra['pointer'] = '/different/measurement'
    bindings.insert(0 if position == 'first' else len(bindings), extra)


@pytest.mark.parametrize('position', ['first', 'last'])
@pytest.mark.parametrize('change', ['value', 'identical', 'provenance'])
@pytest.mark.parametrize('entrypoint', ['validate', 'render'])
def test_plot_rejects_duplicate_metric_binding_ids(tmp_path, position, change, entrypoint):
    data = plot_data(measured_evidence(tmp_path, (16, 64)))
    record = data['statistical_results']['records'][0]
    _duplicate(data['metric_bindings'], record['refs']['estimate'], position, change)
    with pytest.raises(ValueError, match='unique metric binding IDs'):
        if entrypoint == 'validate':
            validate_statistical_data(data)
        else:
            render_figure(tmp_path / 'plot', data, {'metric': 'absolute_error'}, 'line')


@pytest.mark.parametrize('position', ['first', 'last'])
@pytest.mark.parametrize('change', ['value', 'identical', 'provenance'])
def test_table_rejects_duplicate_metric_binding_ids(tmp_path, position, change):
    evidence = calculated_evidence(tmp_path, datasets=1)
    draft = table_draft(evidence)
    record = evidence['statistics']['records'][0]
    _duplicate(evidence['metrics'], record['refs']['estimate'], position, change)
    with pytest.raises(ValueError, match='unique metric binding IDs'):
        materialize_statistical_tables(draft, evidence)


def test_plot_distinct_equal_value_bindings_are_retained(tmp_path):
    data = plot_data(measured_evidence(tmp_path, (16, 64)))
    assert len({item['id'] for item in data['metric_bindings']}) == len(data['metric_bindings'])
    assert validate_statistical_data(data) == data['statistical_results']
    first = data['metric_bindings'][0]
    data['metric_bindings'].append({**first, 'id': 'another-distinct-source'})
    before = deepcopy(data)
    paths = render_figure(tmp_path / 'plot', data, {'metric': 'absolute_error'}, 'line')
    assert Path(paths['svg']).is_file()
    assert data == before


def test_table_distinct_equal_value_bindings_are_retained(tmp_path):
    evidence = calculated_evidence(tmp_path, datasets=1)
    draft = table_draft(evidence)
    expected = materialize_statistical_tables(draft, evidence)
    evidence['metrics'].append({**evidence['metrics'][0], 'id': 'another-distinct-source'})
    before = deepcopy(evidence)
    assert materialize_statistical_tables(draft, evidence) == expected
    assert evidence == before


@pytest.mark.parametrize('position', ['first', 'last'])
def test_comparison_table_rejects_duplicate_measured_binding_ids(tmp_path, position):
    evidence = measured_evidence(tmp_path, (16, 64), paired=True)
    draft = table_draft(evidence, {'kind': 'comparisons'})
    record = evidence['statistics']['comparisons'][0]
    assert record['n_pairs'] == 5
    before = materialize_statistical_tables(draft, evidence)
    assert before != draft
    _duplicate(evidence['metrics'], record['refs']['improvement'], position, 'identical')
    with pytest.raises(ValueError, match='unique metric binding IDs'):
        materialize_statistical_tables(draft, evidence)
