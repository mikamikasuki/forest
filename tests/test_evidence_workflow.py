"""Real numerical processes, files, rendering, and pure protocol validation.

No provider is substituted and no scientific experiment success is simulated.
The test prose is authored input to the renderer, never a purported model reply.
"""
import json
from pathlib import Path
import subprocess
import sys

import pytest
from pybtex.database import parse_string

from research.literature.sources import _crossref
from research.paper.manuscript import collect_evidence, generate_paper, check_paper, compile_paper
from research.paper.evidence import manuscript_prompt, validate_draft
from research.paper.writing import review_defensive_writing, validate_revision_proposal
from research.validation.protocol import validate_idea, validate_experiment
from research.validation.statistics import paired_csv, compare_result_files
from research.validation.review import CHECKS, validate_statistical_review


def computed_evidence(tmp_path):
    folder = tmp_path / 'calculation'
    folder.mkdir()
    # Execute actual quadrature; save observed error and work, not invented scores.
    script = """import json, math
n=10000
integral=sum(math.sin((i+.5)*math.pi/n) for i in range(n))*math.pi/n
json.dump({'integral':integral,'error':abs(integral-2),'intervals':n},open('metrics.json','w'))
"""
    (folder / 'integrate.py').write_text(script)
    result = subprocess.run([sys.executable, 'integrate.py'], cwd=folder, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return collect_evidence([{'id': 'integration-run', 'status': 'completed', 'directory': str(folder)}])


def test_claims_resolve_original_passage_ids_and_prioritize_referenced_passages(tmp_path):
    evidence = computed_evidence(tmp_path)
    run = {'id': 'integration-run', 'status': 'completed', 'directory': evidence['runs'][0]['directory']}
    source = {'id': 'paper1', 'title': 'Fixture paper', 'data': {'passages': [
        {'id': 'original-1', 'page': 1, 'text': 'A measured statement'}]}}
    claim = {'id': 'claim1', 'statement': 'Claim', 'scope': 'fixture', 'evidence_label': 'REPORTED',
             'supporting_evidence': [{'source_id': 'paper1', 'passage_id': 'original-1'}]}
    collected = collect_evidence([run], sources=[source], claims=[claim])
    passage = collected['sources'][0]['passages'][0]
    assert passage['id'] == 'paper1:p0'
    assert passage['locator']['id'] == 'original-1'
    assert collected['claims'][0]['supporting_evidence'] == ['paper1:p0']

    many_source = {'id': 'paper-many', 'title': 'Many passages', 'data': {'passages': [
        {'id': f'original-{i}', 'page': i + 1, 'text': f'Passage {i} ' + 'x' * 1600}
        for i in range(10)]}}
    many_claim = {**claim, 'supporting_evidence': [
        {'source_id': 'paper-many', 'passage_id': 'original-9'}]}
    collected = collect_evidence([run], sources=[many_source], claims=[many_claim])
    passages = collected['sources'][0]['passages']
    assert sum(len(item['text']) for item in passages) <= 6000
    assert any(item['locator'].get('id') == 'original-9' and item['locator'].get('page') == 10
               for item in passages)
    assert collected['claims'][0]['supporting_evidence'] == ['paper-many:p9']
    assert [item['id'] for item in passages] == sorted(item['id'] for item in passages)

    with pytest.raises(ValueError, match='unavailable evidence original-missing'):
        collect_evidence([run], sources=[source], claims=[{**claim, 'supporting_evidence': [
            {'source_id': 'paper1', 'passage_id': 'original-missing'}]}])


def authored_draft():
    return {'title': 'Midpoint quadrature of a sine integral',
            'abstract': 'Midpoint integration gives [[metric:m0]] for the sine integral on its positive half period.',
            'sections': [{'title': 'Method and measured result', 'paragraphs': [
                'The executable evaluates equally spaced midpoints. The recorded absolute error is [[metric:m1]] using [[metric:m2]] intervals.']}],
            'conclusion': 'The computed result agrees with the analytic integral within the recorded numerical error.',
            'claim_ids': []}


def test_actual_numeric_artifact_to_editable_latex(tmp_path):
    evidence = computed_evidence(tmp_path)
    out = tmp_path / 'paper'
    generated = generate_paper(None, out, evidence=evidence, draft=authored_draft())
    assert len(generated['bindings']) == 3
    assert check_paper(out)['issues'] == []
    assert 'integration-run' in (out / 'evidence.json').read_text()
    result = compile_paper(out)
    if result['status'] != 'unavailable':
        assert result['status'] == 'completed', result['log']
        assert (out / 'paper.pdf').read_bytes().startswith(b'%PDF')
    metrics_file = out / generated['bindings'][0]['file']
    values = json.loads(metrics_file.read_text())
    values['integral'] += 1
    metrics_file.write_text(json.dumps(values))
    assert 'stale_metric' in {x['code'] for x in check_paper(out)['issues']}


@pytest.mark.parametrize('text', ['{"accuracy":0.1,"accuracy":0.9}', '{"run":{"accuracy":0.1,"\\u0061ccuracy":0.9}}'])
def test_duplicate_metric_keys_are_not_evidence(tmp_path, text):
    (tmp_path / 'metrics.json').write_text(text)
    with pytest.raises(ValueError, match="Duplicate JSON key 'accuracy'"):
        collect_evidence([{'id': 'run', 'status': 'completed', 'directory': str(tmp_path)}])


def test_duplicate_metric_keys_fail_revalidation(tmp_path):
    evidence = computed_evidence(tmp_path)
    out = tmp_path / 'paper'
    generated = generate_paper(None, out, evidence=evidence, draft=authored_draft())
    for metrics_file in (out / generated['bindings'][0]['file'], Path(evidence['runs'][0]['directory']) / 'metrics.json'):
        text = metrics_file.read_text()
        metrics_file.write_text('{"integral": 0, ' + text.lstrip()[1:])
    assert 'missing_metric' in {issue['code'] for issue in check_paper(out)['issues']}
    with pytest.raises(ValueError, match='Duplicate JSON key'):
        generate_paper(None, tmp_path / 'second', evidence=evidence, draft=authored_draft())


def test_generated_references_keep_library_publication_details(tmp_path):
    computed_evidence(tmp_path)
    article = _crossref({'type': 'journal-article', 'title': ['Deep learning'],
                         'author': [{'given': 'Yann', 'family': 'LeCun'}], 'container-title': ['Nature & Data'],
                         'published': {'date-parts': [[2015]]}, 'volume': '521', 'issue': '7553', 'page': '436-444',
                         'DOI': '10.1038/nature14539'})
    paper = _crossref({'type': 'proceedings-article', 'title': ['A conference paper'],
                       'author': [{'given': 'Alex', 'family': 'Researcher'}],
                       'container-title': ['Proceedings of the Example Conference'], 'page': '10-18'})
    book = _crossref({'type': 'edited-book', 'title': ['A handbook'], 'publisher': 'Example Press',
                      'editor': [{'given': 'Casey', 'family': 'Editor'}]})
    preprint = {'title': 'A preprint', 'authors': [{'name': 'Example Collaboration'}], 'year': 2020,
                'url': 'http://arxiv.org/abs/2001.00001v1'}
    records = {'article': article, 'paper': paper, 'book': book, 'preprint': preprint}
    evidence = collect_evidence(
        [{'id': 'integration-run', 'status': 'completed', 'directory': str(tmp_path / 'calculation')}],
        sources=[{'id': key, 'title': record['title'], 'data': record} for key, record in records.items()])
    draft = authored_draft()
    draft['conclusion'] += ''.join(f' [[source:{key}]]' for key in records)
    out = tmp_path / 'paper'
    generate_paper(None, out, evidence=evidence, draft=draft)

    entries = {entry.fields['title']: entry
               for entry in parse_string((out / 'references.bib').read_text(), 'bibtex').entries.values()}
    exported = entries['Deep learning']
    assert exported.type == 'article'
    assert {key: exported.fields[key] for key in ('journal', 'volume', 'number', 'pages')} == {
        'journal': r'Nature \& Data', 'volume': '521', 'number': '7553', 'pages': '436-444'}
    exported = entries['A conference paper']
    assert exported.type == 'inproceedings'
    assert exported.fields['booktitle'] == 'Proceedings of the Example Conference'
    exported = entries['A handbook']
    assert exported.type == 'book'
    assert exported.fields['publisher'] == 'Example Press'
    assert str(exported.persons['editor'][0]) == 'Editor, Casey'
    # A source without a venue has nothing an @article entry could name.
    exported = entries['A preprint']
    assert exported.type == 'misc'
    assert str(exported.persons['author'][0]) == 'Collaboration, Example'
    assert check_paper(out)['issues'] == []


def test_no_case_fallback_or_fabricated_reference(tmp_path):
    with pytest.raises(ValueError, match='requires actual run evidence'):
        generate_paper(tmp_path, tmp_path / 'paper')
    with pytest.raises(ValueError, match='not completed'):
        collect_evidence([{'id': 'not-finished', 'status': 'running', 'directory': str(tmp_path)}])
    evidence = computed_evidence(tmp_path)
    draft = authored_draft()
    draft['abstract'] += ' [[source:nonexistent]]'
    with pytest.raises(ValueError, match='unavailable source'):
        validate_draft(draft, evidence)
    assert 'Never invent' in manuscript_prompt(evidence, 'Check numerical integration')


def test_contrary_evidence_must_be_referenced(tmp_path):
    evidence = computed_evidence(tmp_path)
    evidence['claims'] = [{'id': 'accuracy', 'statement': 'Accuracy depends on resolution', 'scope': 'This integral',
                           'evidence_label': 'MEASURED', 'supporting_evidence': ['m0'], 'contrary_evidence': ['m1']}]
    draft = authored_draft()
    draft['claim_ids'] = ['accuracy']
    draft['sections'][0]['paragraphs'] = ['The recorded integral is [[metric:m0]].']
    with pytest.raises(ValueError, match='omits contrary evidence'):
        validate_draft(draft, evidence)


def test_edits_change_artifacts_without_locking_and_stale_macro_is_detected(tmp_path):
    evidence = computed_evidence(tmp_path)
    out = tmp_path / 'paper'
    generate_paper(None, out, evidence=evidence, draft=authored_draft())
    macro = out / 'results_macros.tex'
    macro.write_text(macro.read_text().replace('10000', '10001'))
    assert 'stale_macro' in {x['code'] for x in check_paper(out)['issues']}
    metric_file = Path(evidence['runs'][0]['directory']) / 'metrics.json'
    metric_file.write_text('{"integral":3}')
    with pytest.raises(ValueError, match='changed during drafting'):
        generate_paper(None, out, evidence=evidence, draft=authored_draft())


def test_defensive_review_changes_only_matched_spans():
    text = 'Measured error decreased. It may potentially improve resolution. More research is needed.'
    review = review_defensive_writing(text)
    assert len(review['edits']) == 2
    assert review['edits'][0]['original'] == 'may potentially'
    assert review['edits'][0]['replacement'] == 'may'
    assert review['edits'][1]['requires_evidence_judgment']
    assert review['edits'][1]['replacement'] is None
    validate_revision_proposal(text, {'edits': [review['edits'][0]]})
    with pytest.raises(ValueError, match='exact existing'):
        validate_revision_proposal(text, {'edits': [{'original': 'Invented old text', 'replacement': 'New'}]})


def test_paired_observed_results_and_actual_recomputation(tmp_path):
    # Directly calculate two quadrature rules against the analytic integral.
    import math
    path = tmp_path / 'errors.csv'
    rows = ['unit,baseline,candidate']
    for n in (20, 30, 50, 80, 120, 200):
        baseline = abs(sum(math.sin(i * math.pi / n) for i in range(n)) * math.pi / n - 2)
        candidate = abs(sum(math.sin((i + .5) * math.pi / n) for i in range(n)) * math.pi / n - 2)
        rows.append(f'{n},{baseline},{candidate}')
    path.write_text('\n'.join(rows))
    first = tmp_path / 'first.json'
    second = tmp_path / 'second.json'
    computed = paired_csv(path, unit_column='unit', baseline_column='baseline', candidate_column='candidate', output=first)
    paired_csv(path, unit_column='unit', baseline_column='baseline', candidate_column='candidate', output=second)
    assert computed['unit_count'] == 6 and computed['improvement'] > 0
    assert computed['ci_low'] > 0
    assert compare_result_files(first, second)['status'] == 'NUMERIC_MATCH'
    changed = json.loads(second.read_text())
    changed['improvement'] += .1
    second.write_text(json.dumps(changed))
    assert compare_result_files(first, second)['status'] == 'NUMERIC_DIFFERENCE'


def idea():
    return {'title': 'Test midpoint quadrature', 'claim': 'Midpoints reduce error',
            'baseline': 'Left endpoints', 'experiment': 'Compare observed errors', 'metric': 'absolute error',
            'experiment_duty': 'mechanism', 'best_estimate': 'Symmetric local errors cancel',
            'probability_range': [.7, .9], 'confidence': 'High', 'evidence_label': 'ESTIMATED',
            'why': 'Taylor expansion', 'against': 'Nonsmooth integrands break the derivation',
            'decisive_unknown': 'Smoothness of the target integrand', 'cheapest_resolution': 'Check the derivative',
            'base_case': {'most_likely_outcome': 'Lower error', 'current_best_estimate': 'Second-order convergence',
                          'pre_experiment_bet': 'Midpoints win for smooth functions',
                          'probability_any_signal': [.7, .9], 'probability_meaningful_improvement': [.6, .8],
                          'probability_publishable_finding': [.01, .05], 'biggest_reason_to_work': 'Symmetry',
                          'biggest_reason_to_fail': 'Non-smoothness', 'first_experiment': 'Evaluate the actual integrand'}}


def test_probability_and_nine_conclusion_contract():
    valid = idea()
    assert validate_idea(valid)['evidence_label'] == 'ESTIMATED'
    valid['evidence_label'] = 'MEASURED'
    with pytest.raises(ValueError, match='ESTIMATED'):
        validate_idea(valid)
    valid = idea()
    del valid['base_case']['first_experiment']
    with pytest.raises(ValueError, match='first_experiment'):
        validate_idea(valid)


def test_confirmation_does_not_relabel_selection_data():
    plan = {'research_question': 'Does the candidate lower error?', 'hypothesis': 'Error decreases',
            'baseline': 'A', 'candidate': 'B', 'metric': 'absolute error', 'statistical_unit': 'Independent problem',
            'split_policy': 'Separate problems', 'selection_policy': 'Development only',
            'decision_rule': 'Exceed effect threshold', 'argumentative_duty': 'effectiveness',
            'meaningful_effect': .01, 'phase': 'confirmatory', 'test_used_for_selection': True}
    with pytest.raises(ValueError, match='not used for selection'):
        validate_experiment(plan)
    plan.update(phase='exploratory')
    assert validate_experiment(plan)['editing_policy'].startswith('Editable')


@pytest.mark.parametrize('parent', ['', 'workspace'], ids=['run', 'workspace'])
@pytest.mark.parametrize(('name', 'text', 'key'), [
    ('config.json', '{"dataset_version":"v1","dataset_version":"v2"}', 'dataset_version'),
    ('design.json', r'{"trials":[{"seed":1,"\u0073eed":2}]}', 'seed'),
    ('environment.json', '{"versions":{"python":"3.11","python":"3.12"}}', 'python'),
], ids=['config', 'nested-design', 'nested-environment'])
def test_duplicate_method_artifact_keys_are_not_evidence(tmp_path, parent, name, text, key):
    (tmp_path / 'metrics.json').write_text('{"score":0.9}')
    artifact = tmp_path / parent / name
    artifact.parent.mkdir(exist_ok=True)
    artifact.write_text(text)
    with pytest.raises(ValueError, match=f"Duplicate JSON key '{key}'") as error:
        collect_evidence([{'id': 'run', 'status': 'completed', 'directory': str(tmp_path)}])
    assert artifact.relative_to(tmp_path).as_posix() in str(error.value)


def test_method_artifact_keys_can_recur_in_separate_objects(tmp_path):
    (tmp_path / 'metrics.json').write_text('{"score":0.9}')
    design = {'trials': [{'seed': 1}, {'seed': 2}]}
    (tmp_path / 'design.json').write_text(json.dumps(design))
    evidence = collect_evidence([{'id': 'run', 'status': 'completed', 'directory': str(tmp_path)}])
    assert evidence['runs'][0]['method_context']['design.json'] == design


def test_method_context_excludes_credentials_but_retains_actual_parameters(tmp_path):
    evidence = computed_evidence(tmp_path)
    run = evidence['runs'][0]
    run['config'] = {'command': ['python', 'integrate.py'], 'parameters': {'intervals': 10000},
                     'env': {'PASSWORD': 'private'}, 'provider_snapshot': {'credential_ref': 'private'}}
    collected = collect_evidence([run])
    context = collected['runs'][0]['method_context']
    assert context['parameters']['intervals'] == 10000
    assert 'private' not in json.dumps(context)


def test_statistical_catalog_coverage_is_not_a_fabricated_pass():
    review = {'checks': [{'id': key, 'status': 'not_assessed', 'finding': 'No relevant study material supplied',
                          'evidence': [], 'resolution': question} for key, question in CHECKS.items()],
              'reproducibility_status': 'not_rerun'}
    result = validate_statistical_review(review)
    assert result['catalog_coverage'] == 11
    assert result['assessed_count'] == 0
    with pytest.raises(ValueError, match='source-bound rerun comparison'):
        validate_statistical_review({**review, 'reproducibility_status': 'rerun_reviewed'})
    review['checks'][0]['status'] = 'supported'
    with pytest.raises(ValueError, match='requires supplied evidence'):
        validate_statistical_review(review)


def test_statistical_rerun_review_requires_a_completed_bound_comparison():
    from research.validation.review import source_bound_rerun_comparisons, statistical_review_prompt

    comparison = {"producer_run_id": "producer", "verifier_run_id": "verifier", "check_id": "compare"}
    accepted = {"producer_run_id": "producer", "verification_run_id": "verifier",
                "verification_status": "accepted", "checks": [
                    {"id": "compare", "kind": "numeric_compare", "status": "accepted"},
                    {"id": "coverage", "kind": "csv_coverage", "status": "accepted"},
                ]}
    context = {"runs": [
        {"id": "producer", "kind": "experiment", "status": "completed", "verification": {"verifications": [
            accepted,
            {**accepted, "producer_run_id": "another-producer"},
            {**accepted, "verification_run_id": "pending-verifier"},
            {**accepted, "verification_status": "inconclusive"},
        ]}},
        {"id": "verifier", "kind": "verification", "status": "completed"},
        {"id": "pending-verifier", "kind": "verification", "status": "running"},
    ]}
    comparisons = source_bound_rerun_comparisons(context)
    assert comparisons == [comparison]
    assert json.dumps(comparisons) in statistical_review_prompt(context, rerun_comparisons=comparisons)

    review = {"checks": [
        {"id": key, "status": "not_assessed", "finding": "No assessment", "evidence": [], "resolution": question}
        for key, question in CHECKS.items()
    ], "reproducibility_status": "rerun_reviewed", "rerun_evidence": comparison}
    with pytest.raises(ValueError, match="requires an assessed check"):
        validate_statistical_review(review, rerun_comparisons=comparisons)

    review["checks"][0].update(status="supported", finding="Compared the source and repeat",
                               evidence=["compare"])
    validated = validate_statistical_review(review, rerun_comparisons=comparisons)
    assert validated["rerun_evidence"] == comparison
    assert validated["reproducibility_status"] == "rerun_reviewed"
    forged = {**review, "rerun_evidence": {**comparison, "check_id": "invented"}}
    with pytest.raises(ValueError, match="source-bound rerun comparison"):
        validate_statistical_review(forged, rerun_comparisons=comparisons)

    unrelated = validate_statistical_review({**review, "reproducibility_status": "numeric_comparison_only"})
    assert "rerun_evidence" not in unrelated
