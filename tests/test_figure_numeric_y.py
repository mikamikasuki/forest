"""Check actual plotted ordinates, not just successful file generation."""
from copy import deepcopy

import numpy as np
import pytest
from matplotlib.axes import Axes

from research.figures.render import render_figure


@pytest.mark.parametrize('kind', ['bar', 'line'])
@pytest.mark.parametrize('values', [['0.8', '0.1', '0.5'], [0.8, 0.1, 0.5]])
def test_raw_numeric_y_coordinates(tmp_path, monkeypatch, kind, values):
    rows = [{'dataset': str(i), 'method': 'observed', 'step': i, 'brier': y}
            for i, y in enumerate(values)]
    original = deepcopy(rows)
    plotted = []
    name = 'bar' if kind == 'bar' else 'plot'
    method = getattr(Axes, name)

    def record(ax, *args, **kwargs):
        result = method(ax, *args, **kwargs)
        plotted.extend([p.get_height() for p in result] if kind == 'bar'
                       else result[0].get_ydata(orig=False))
        return result

    monkeypatch.setattr(Axes, name, record)
    render_figure(tmp_path, rows, {'x': 'step'}, kind=kind)
    np.testing.assert_allclose(plotted, [0.8, 0.1, 0.5])
    assert rows == original


@pytest.mark.parametrize('kind', ['bar', 'line'])
@pytest.mark.parametrize('value', ['not-a-number', 'NaN', 'inf'])
def test_invalid_y_values_are_rejected(tmp_path, kind, value):
    with pytest.raises(ValueError, match='finite numeric'):
        render_figure(tmp_path, [{'dataset': 'one', 'method': 'observed',
                                'step': 0, 'brier': value}], {'x': 'step'}, kind=kind)


def test_numeric_strings_use_numeric_aggregation_and_intervals(tmp_path, monkeypatch):
    heights = []
    bars = Axes.bar

    def record(ax, *args, **kwargs):
        result = bars(ax, *args, **kwargs)
        heights.extend(p.get_height() for p in result)
        return result

    monkeypatch.setattr(Axes, 'bar', record)
    rows = [{'dataset': 'one', 'method': 'observed', 'seed': seed, 'brier': y}
            for seed, y in enumerate(['0.8', '0.1'])]
    original = deepcopy(rows)
    render_figure(tmp_path / 'aggregate', rows,
                  {'aggregation': {'method': 'mean', 'unit': 'seed', 'uncertainty': 'sd'}})
    np.testing.assert_allclose(heights, [0.45])
    assert rows == original
    heights.clear()
    render_figure(tmp_path / 'interval', [{'dataset': 'one', 'method': 'observed',
                  'brier': '0.8', 'lower': 0.7, 'upper': 0.9}],
                  {'error': {'type': 'interval', 'lower': 'lower', 'upper': 'upper', 'unit': 'seed'}})
    np.testing.assert_allclose(heights, [0.8])
