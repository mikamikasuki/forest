"""Raw line trajectories must retain a single dataset and measured x coordinates."""
from copy import deepcopy

from matplotlib.axes import Axes
import matplotlib.pyplot as plt
import pytest

from research.figures.render import render_figure


def _rows(x_values, datasets=None, x='steps'):
    rows = [{'method': 'A', x: value, 'score': .8 + i / 10}
            for i, value in enumerate(x_values)]
    if datasets is not None:
        for row, dataset in zip(rows, datasets):
            row['dataset'] = dataset
    return rows


@pytest.mark.parametrize('datasets', [('D1', 'D2'), ('D1', None), ('D1', ' '), (None, None)])
def test_raw_line_requires_one_known_dataset(tmp_path, datasets):
    rows = _rows([10, 20], datasets)
    with pytest.raises(ValueError, match='one identified dataset'):
        render_figure(tmp_path, rows, {'x': 'steps', 'metric': 'score'}, 'line')


@pytest.mark.parametrize('x', ['seed', 'random seed', 'repeat'])
def test_raw_line_rejects_repetition_x(tmp_path, x):
    with pytest.raises(ValueError, match='repetition identity'):
        render_figure(tmp_path, _rows([1, 2], ('D', 'D'), x),
                      {'x': x, 'metric': 'score'}, 'line')


@pytest.mark.parametrize('bad', [float('inf'), float('-inf'), float('nan'), None, True, '20', 'step20'])
def test_raw_line_requires_actual_finite_numeric_x(tmp_path, bad):
    with pytest.raises(ValueError, match='finite numeric x'):
        render_figure(tmp_path, _rows([10, bad]), {'x': 'steps', 'metric': 'score'}, 'line')


@pytest.mark.parametrize('dataset', [None, 'D', 0, ' D '])
@pytest.mark.parametrize('multiple_methods', [False, True])
def test_raw_line_preserves_measured_coordinates(tmp_path, monkeypatch, dataset, multiple_methods):
    rows = _rows([20, 2.5, 10], None if dataset is None else [dataset] * 3)
    if multiple_methods:
        rows += [{**r, 'method': 'B'} for r in deepcopy(rows)]
    original = deepcopy(rows)
    captured = []
    plot = Axes.plot

    def capture(self, *args, **kwargs):
        lines = plot(self, *args, **kwargs)
        captured.extend((line.get_label(), list(line.get_xdata(orig=False)),
                         list(line.get_ydata(orig=False))) for line in lines)
        return lines

    monkeypatch.setattr(Axes, 'plot', capture)
    output = render_figure(tmp_path, rows, {'x': 'steps', 'metric': 'score'}, 'line')
    assert len(captured) == (2 if multiple_methods else 1)
    for label, x, y in captured:
        assert label in ('A', 'B')
        assert x == [2.5, 10, 20]
        assert y == pytest.approx([.9, 1., .8])
    assert rows == original
    assert output['svg']
    plt.close('all')
