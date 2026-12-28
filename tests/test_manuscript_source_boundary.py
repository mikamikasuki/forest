from pathlib import Path
from types import SimpleNamespace

import pytest

from research.paper.manuscript import compile_paper


def _paper(tmp_path, text):
    paper = tmp_path / 'project' / 'runs' / 'run-1' / 'paper'
    paper.mkdir(parents=True)
    (paper / 'paper.tex').write_text(text)
    return paper


def test_compile_rejects_tex_include_escaping_the_paper_directory(tmp_path, monkeypatch):
    secret = tmp_path / 'host-private-fixture.tex'
    secret.write_text('Visible host-private fixture text.')
    paper = _paper(tmp_path, r'''\documentclass{article}
\begin{document}
\input{../../../../../host-private-fixture.tex}
\end{document}
''')
    monkeypatch.setattr('research.paper.manuscript.shutil.which',
                        lambda name: '/usr/bin/tectonic' if name == 'tectonic' else None)
    monkeypatch.setattr('research.paper.manuscript.subprocess.run',
                        lambda *args, **kwargs: pytest.fail('compiler must not run for an escaping include'))

    with pytest.raises(ValueError, match='outside the manuscript directory'):
        compile_paper(paper)


def test_compile_allows_relative_tex_includes_inside_the_paper_directory(tmp_path, monkeypatch):
    paper = _paper(tmp_path, r'''\documentclass{article}
\begin{document}
\input{sections/intro.tex}
\end{document}
''')
    (paper / 'sections').mkdir()
    (paper / 'sections' / 'intro.tex').write_text('Inside text.')
    monkeypatch.setattr('research.paper.manuscript.shutil.which',
                        lambda name: '/usr/bin/tectonic' if name == 'tectonic' else None)

    def run(command, **kwargs):
        Path(kwargs['cwd'], 'paper.pdf').write_bytes(b'%PDF-1.4\n')
        return SimpleNamespace(returncode=0, stdout='compiled')

    monkeypatch.setattr('research.paper.manuscript.subprocess.run', run)

    result = compile_paper(paper)

    assert result['status'] == 'completed'
