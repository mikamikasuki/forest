"""Plain manuscript reference casing must agree with placement and evidence."""
from copy import deepcopy
import json

import pytest

from research.paper.evidence import collect_evidence, write_manuscript
from research.paper.structure import normalize_crossreferences, visual_placements


@pytest.mark.parametrize(('text', 'expected'), [
    ('Tables tab:a, and tab:b.', 'Tables [[ref:tab:a]], and [[ref:tab:b]].'),
    ('tables tab:a.', 'tables [[ref:tab:a]].'),
    ('TABLES tab:a AND TAB:Other.', 'TABLES [[ref:tab:a]] AND [[ref:TAB:Other]].'),
    ('Figures FIG:Main or fig:lower.', 'Figures [[ref:FIG:Main]] or [[ref:fig:lower]].'),
    ('equations eq:x, AND EQ:Y.', 'equations [[ref:eq:x]], AND [[ref:EQ:Y]].'),
    ('Figure [[ref:FIG:Main]].', 'Figure [[ref:FIG:Main]].'),
    ('The table is described later.', 'The table is described later.'),
])
def test_plain_references_preserve_words_and_exact_label_identity(text, expected):
    labels = {'tab:a': 'table', 'tab:b': 'table', 'TAB:Other': 'table',
              'FIG:Main': 'figure', 'fig:lower': 'figure', 'eq:x': 'equation',
              'EQ:Y': 'equation'}
    assert normalize_crossreferences(text, labels) == expected


@pytest.mark.parametrize(('text', 'kind'), [
    ('TABLES eq:x.', 'table'),
    ('figures fig:MAIN.', 'figure'),
    ('Tables tab:other.', 'table'),
    ('Equations eq:x and TAB:Other.', 'equation'),
])
def test_case_insensitive_syntax_does_not_weaken_case_sensitive_label_checks(text, kind):
    labels = {'eq:x': 'equation', 'FIG:Main': 'figure', 'TAB:Other': 'table'}
    with pytest.raises(ValueError, match='matching ' + kind + ' label'):
        normalize_crossreferences(text, labels)


def test_visual_placement_recognizes_exact_label_with_mixed_case_prefix():
    section = {'paragraphs': ['See FIGURE FIG:Main.', 'Later reasoning.'],
               'blocks': [{'type': 'figure', 'label': 'FIG:Main'}]}
    original = deepcopy(section)
    placement = visual_placements(section)[0]
    assert placement['after'] == 'paragraph-0'
    assert placement['block_index'] == 1
    assert placement['authored_block_index'] == 2
    assert placement['first_reference_block'] == 0
    assert placement['anchor_source'] == 'first_reference'
    assert placement['has_local_reference'] is True
    assert section == original


@pytest.mark.parametrize(('text', 'label'), [
    ('Table tab:summary.', 'tab:summary'),
    ('TABLES tab:summary.', 'tab:summary'),
    ('table TAB:Summary.', 'TAB:Summary'),
])
def test_actual_manuscript_reference_layout_and_evidence_agree(tmp_path, text, label):
    run = tmp_path / 'run'
    run.mkdir()
    (run / 'metrics.json').write_text(json.dumps({'sum': sum([1, 2, 3])}))
    evidence = collect_evidence([{'id': 'arithmetic', 'status': 'completed',
                                  'directory': str(run)}], [])
    draft = {'title': 'Formatting check', 'abstract': 'The computed sum is [[metric:m0]].',
             'conclusion': 'The arithmetic is recomputable.', 'claim_ids': [],
             'sections': [{'title': 'Evidence', 'paragraphs': [text, 'Later reasoning.'],
                           'blocks': [{'type': 'table', 'label': label, 'caption': 'Computed sum.',
                                       'columns': ['Sum'], 'rows': [['[[metric:m0]]']]}]}]}
    original = deepcopy(draft)
    output = tmp_path / 'paper'
    result = write_manuscript(output, evidence, draft)
    tex = (output / 'paper.tex').read_text()
    phrase = text.replace(label, r'\ref{' + label + '}')
    assert phrase in tex
    assert tex.index(phrase) < tex.index(r'\label{' + label + '}') < tex.index('Later reasoning.')
    assert result['evidence_report']['cross_references'] == [{'label': label, 'type': 'table'}]
    assert result['evidence_report']['referenced_metrics'] == ['m0']
    assert [binding['value'] for binding in result['bindings']] == [6]
    assert draft == original


@pytest.mark.parametrize('text', [
    'F\u0130GURE fig:main.',  # capital I with dot, matched by Unicode IGNORECASE
    'F\u0131GURE fig:main.',  # dotless i
    'Figure\u017f fig:main.',  # long s
    'Table\u017f tab:main.',
    'Equation\u017f eq:main.',
    'Figure F\u0130G:main.',
    'Figure F\u0131G:main.',
])
def test_non_ascii_reference_type_spellings_stay_literal(text):
    labels = {'fig:main': 'figure', 'tab:main': 'table', 'eq:main': 'equation'}
    assert normalize_crossreferences(text, labels) == text


@pytest.mark.parametrize(('text', 'label', 'kind'), [
    ('F\u0130GURE fig:main.', 'fig:main', 'figure'),
    ('F\u0131GURE fig:main.', 'fig:main', 'figure'),
    ('Figure\u017f fig:main.', 'fig:main', 'figure'),
    ('Table\u017f tab:main.', 'tab:main', 'table'),
    ('Figure F\u0130G:main.', 'fig:main', 'figure'),
    ('Figure F\u0131G:main.', 'fig:main', 'figure'),
])
def test_non_ascii_type_spellings_do_not_anchor_visuals(text, label, kind):
    section = {'paragraphs': [text, 'Later reasoning.'],
               'blocks': [{'type': kind, 'label': label}]}
    placement = visual_placements(section)[0]
    assert placement['after'] == 'paragraph-1'
    assert placement['block_index'] == 2
    assert placement['anchor_source'] == 'authored_order'
    assert placement['first_reference_block'] is None
    assert placement['has_local_reference'] is False


def test_ascii_reference_syntax_preserves_unicode_spacing_and_word_boundaries():
    labels = {'FIG:Main': 'figure', 'fig:main': 'figure'}
    text = 'Context\N{NO-BREAK SPACE}FIGURE\N{NO-BREAK SPACE}FIG:Main.'
    assert normalize_crossreferences(text, labels) == 'Context\N{NO-BREAK SPACE}FIGURE [[ref:FIG:Main]].'
    text = 'caf\N{LATIN SMALL LETTER E WITH ACUTE}Figure fig:main.'
    assert normalize_crossreferences(text, labels) == text
    text = 'Figures fig:main and F\u0130G:Main.'
    assert normalize_crossreferences(text, labels) == 'Figures [[ref:fig:main]] and F\u0130G:Main.'
