"""Statistical display bindings must be numeric, not merely compare equal."""
from copy import deepcopy

import pytest

from research.figures.render import render_figure
from research.figures.statistical import validate_statistical_data
from research.paper.tables import materialize_statistical_tables
from tests.test_statistical_presentation import measured_evidence, plot_data
from tests.test_statistical_tables import calculated_evidence, table_draft


@pytest.fixture
def plot_fixture(tmp_path):
    return plot_data(measured_evidence(tmp_path, (16, 64)))


@pytest.fixture
def table_fixture(tmp_path):
    return calculated_evidence(tmp_path, datasets=1)


def _replace_binding(record, bindings, field, value, bound):
    record[field] = value
    next(item for item in bindings if item['id'] == record['refs'][field])['value'] = bound


@pytest.mark.parametrize('value,bound', [(0, False), (1, True), (0., False), (1., True)])
@pytest.mark.parametrize('field', ['estimate', 'sd'])
def test_plot_rejects_boolean_source_binding(plot_fixture, field, value, bound):
    record = plot_fixture['statistical_results']['records'][0]
    _replace_binding(record, plot_fixture['metric_bindings'], field, value, bound)
    with pytest.raises(ValueError, match='does not match'):
        validate_statistical_data(plot_fixture)


@pytest.mark.parametrize('value,bound', [(0, False), (1, True), (0., False), (1., True)])
@pytest.mark.parametrize('field', ['estimate', 'sd'])
def test_table_rejects_boolean_source_binding(table_fixture, field, value, bound):
    record = table_fixture['statistics']['records'][0]
    _replace_binding(record, table_fixture['metrics'], field, value, bound)
    with pytest.raises(ValueError, match='does not match'):
        materialize_statistical_tables(table_draft(table_fixture), table_fixture)


@pytest.mark.parametrize('bound', ['1', None, float('nan'), float('inf')])
def test_nonnumeric_or_nonfinite_source_binding_rejected(plot_fixture, table_fixture, bound):
    _replace_binding(plot_fixture['statistical_results']['records'][0],
                     plot_fixture['metric_bindings'], 'estimate', 1, bound)
    with pytest.raises(ValueError, match='does not match'):
        validate_statistical_data(plot_fixture)
    _replace_binding(table_fixture['statistics']['records'][0],
                     table_fixture['metrics'], 'estimate', 1, bound)
    with pytest.raises(ValueError, match='does not match'):
        materialize_statistical_tables(table_draft(table_fixture), table_fixture)


@pytest.mark.parametrize('value,bound', [(0, 0.), (1., 1), (1, 1.), (0., 0)])
def test_equal_int_and_float_binding_retained(plot_fixture, table_fixture, value, bound):
    _replace_binding(plot_fixture['statistical_results']['records'][0],
                     plot_fixture['metric_bindings'], 'estimate', value, bound)
    assert validate_statistical_data(plot_fixture) == plot_fixture['statistical_results']
    _replace_binding(table_fixture['statistics']['records'][0],
                     table_fixture['metrics'], 'estimate', value, bound)
    original = table_draft(table_fixture)
    computed = materialize_statistical_tables(original, table_fixture)
    assert computed != original


def test_genuine_measured_binding_materialization_unchanged(tmp_path, plot_fixture, table_fixture):
    before = deepcopy(plot_fixture)
    report = render_figure(tmp_path / 'line', plot_fixture, {'metric': 'absolute_error'}, 'line')
    assert report['svg'] and plot_fixture == before
    original = table_draft(table_fixture)
    computed = materialize_statistical_tables(original, table_fixture)
    assert materialize_statistical_tables(computed, table_fixture) == computed
