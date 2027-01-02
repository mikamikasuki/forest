import json
from pathlib import Path

import pytest
from matplotlib.axes import Axes

from research.figures.render import render_figure


def test_interval_rows_follow_first_seen_colors_and_numeric_bounds(tmp_path, monkeypatch):
    calls = []
    original = Axes.errorbar

    def capture(self, x, y, **kwargs):
        calls.append((x, y, kwargs['xerr'], kwargs['color']))
        return original(self, x, y, **kwargs)

    monkeypatch.setattr(Axes, 'errorbar', capture)
    rows = [dict(dataset=str(i), method=m, score='3', low='1', high='4')
            for i, m in enumerate(['Z', 'A', 'Z', 'B'])]
    style = dict(metric='score', palette=['red', 'blue'],
                 error=dict(type='interval', unit='seed', lower='low', upper='high'))
    paths = render_figure(tmp_path, rows, style, kind='forest')
    assert calls == [(3, i, [[2], [1]], color)
                     for i, color in enumerate(['red', 'blue', 'red', 'red'])]
    report = json.loads(Path(paths['report']).read_text())
    assert report['selected_methods'] == ['Z', 'A', 'B']
    assert report['displayed_measurements'] == rows
    for fmt in ('png', 'pdf', 'svg'):
        assert Path(paths[fmt]).stat().st_size


@pytest.mark.parametrize('bad', ['nan', '5', 'oops'])
def test_invalid_lower_interval_still_rejected(tmp_path, bad):
    style = dict(metric='score', error=dict(type='interval', unit='seed', lower='low', upper='high'))
    rows = [dict(dataset='D', method='M', score='3', low=bad, high='4')]
    with pytest.raises(ValueError, match='Forest intervals must be finite'):
        render_figure(tmp_path, rows, style, kind='forest')
