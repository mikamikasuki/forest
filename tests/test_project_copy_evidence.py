"""Copied submission artifacts must remap structured run references."""
import json

from research.publication.copy import remap_publication_artifact


MAPPING = {'run-measured': 'run-measured-copy', 'run-analysis': 'run-analysis-copy',
           'run-review': 'run-review-copy', 'run-compile': 'run-compile-copy'}


def remap(value):
    if isinstance(value, dict):
        return {key: remap(item) for key, item in value.items()}
    if isinstance(value, list):
        return [remap(item) for item in value]
    if not isinstance(value, str):
        return value
    if value in MAPPING:
        return MAPPING[value]
    parts = value.split('/')
    for index in range(1, len(parts)):
        if parts[index - 1] in {'runs', 'branches', 'figures'} and parts[index] in MAPPING:
            parts[index] = MAPPING[parts[index]]
    return '/'.join(parts)


def test_submission_evidence_run_references_are_remapped_on_copy():
    evidence = {
        'central_claim': 'Provenance note for run-measured stays authored text',
        'measured_cells': [{'dataset': 'D', 'method': 'C', 'seed': 1, 'study': 'E',
                            'run_id': 'run-measured', 'raw_path': 'observations.csv'}],
        'analysis_run_ids': ['run-analysis'],
        'reviewer_run_ids': ['run-review'],
        'acceptance_handoffs': ['run-measured', 'run-analysis'],
        'statistics': [{'analysis_run_id': 'run-analysis', 'effect': 1.0,
                        'ci_low': 0.1, 'ci_high': 1.9}],
        'analysis_assessments': [{'analysis_run_id': 'run-analysis',
                                  'secondary_analysis_run_id': 'run-review',
                                  'relation': 'agreement', 'scope': 'primary'}],
        'manuscript': {'source_path': 'runs/run-compile/workspace/main.tex',
                       'compile_run_id': 'run-compile'},
    }
    data = json.dumps(evidence).encode('utf-8')

    result = remap_publication_artifact('submission_evidence.json', data, {}, remap)

    assert result is not None
    copied = json.loads(result)
    assert copied['central_claim'] == evidence['central_claim']
    assert copied['measured_cells'][0]['run_id'] == 'run-measured-copy'
    assert copied['measured_cells'][0]['raw_path'] == 'observations.csv'
    assert copied['analysis_run_ids'] == ['run-analysis-copy']
    assert copied['reviewer_run_ids'] == ['run-review-copy']
    assert copied['acceptance_handoffs'] == ['run-measured-copy', 'run-analysis-copy']
    assert copied['statistics'][0]['analysis_run_id'] == 'run-analysis-copy'
    assert copied['analysis_assessments'][0]['analysis_run_id'] == 'run-analysis-copy'
    assert copied['analysis_assessments'][0]['secondary_analysis_run_id'] == 'run-review-copy'
    assert copied['manuscript']['compile_run_id'] == 'run-compile-copy'
    assert copied['manuscript']['source_path'] == 'runs/run-compile-copy/workspace/main.tex'


def test_review_and_custom_manifest_remap_but_arbitrary_files_do_not():
    review = json.dumps({'verdict': 'ready', 'reviewed_run_ids': ['run-measured', 'run-compile'],
                         'unresolved_issues': []}).encode('utf-8')
    assert json.loads(remap_publication_artifact(
        'runs/run-review/workspace/submission_review.json', review, {}, remap)
    )['reviewed_run_ids'] == ['run-measured-copy', 'run-compile-copy']

    config = {'publication_profile': {'evidence_manifest': 'audit/evidence.json'}}
    evidence = json.dumps({'measured_cells': [{'run_id': 'run-measured'}]}).encode('utf-8')
    assert json.loads(remap_publication_artifact('audit/evidence.json', evidence, config, remap)
    )['measured_cells'][0]['run_id'] == 'run-measured-copy'

    arbitrary = json.dumps({'run_id': 'run-measured'}).encode('utf-8')
    assert remap_publication_artifact('notes/other.json', arbitrary, config, remap) is None
