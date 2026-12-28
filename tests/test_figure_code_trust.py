import pytest

from research.figures.code_trust import require_trusted_custom_code, untrust_imported_figure


def test_imported_custom_figure_code_requires_explicit_trust():
    imported = untrust_imported_figure({
        'kind': 'bar',
        'code_origin': 'custom',
        'code': "from pathlib import Path\nPath('figure.svg').write_text('<svg/>')\n",
        'code_trusted': True,
    })
    assert imported['code_trusted'] is False
    with pytest.raises(ValueError, match='explicit owner trust'):
        require_trusted_custom_code(imported)

    owned = {**imported, 'code_trusted': True}
    assert require_trusted_custom_code(owned) is True


def test_imported_untrusted_code_cannot_be_self_certified_by_archive():
    figure = {
        'kind': 'bar',
        'code_origin': 'custom',
        'code': "from pathlib import Path\nPath('figure.svg').write_text('<svg/>')\n",
    }
    with pytest.raises(ValueError, match='explicit owner trust'):
        require_trusted_custom_code(figure)

    renderer = {'kind': 'bar', 'code': '# renderer source', 'code_origin': 'renderer'}
    assert require_trusted_custom_code(renderer) is False
