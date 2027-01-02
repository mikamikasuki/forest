"""Handoffs check actual editable files and genuine arithmetic, not simulations."""
from copy import deepcopy
import json
import math
import os

import pytest

from research.validation.handoff import check_contract, validate_contract
from research.validation.statistics import paired_csv


@pytest.fixture
def workspaces(tmp_path):
    producer, verifier = tmp_path / 'producer', tmp_path / 'verifier'
    producer.mkdir()
    verifier.mkdir()
    return producer, verifier


def contract(*checks):
    return {'producer_node_id': 'experiment', 'checks': list(checks)}


def numeric(**options):
    return {'id': 'scores', 'kind': 'numeric_compare', 'source': 'metrics.json', 'repeat': 'metrics.json',
            'absolute_tolerance': 0, 'relative_tolerance': 0, **options}


def write_json(path, value):
    path.write_text(json.dumps(value))


@pytest.mark.parametrize('change,problem', [
    ('none', None), ('unit', 'declared_units'), ('missing', 'missing_value'),
    ('type', 'column_type'), ('leak', 'split_leakage'), ('duplicate', 'duplicate_sample_identity'),
    ('count', 'split_counts')])
def test_raw_data_contract_checks_actual_schema_units_missing_identities_and_split(workspaces, change, problem):
    producer, verifier = workspaces
    rows = ['s1,0,train,1.5', 's2,0,test,2.5']
    units = {'units': {'measurement': 'dimensionless', 'value': 'kg'}}
    if change == 'unit': units['units']['value'] = 'g'
    if change == 'missing': rows[1] = 's2,0,test,'
    if change == 'type': rows[1] = 's2,0.5,test,2.5'
    if change == 'leak': rows[1] = 's1,1,test,2.5'
    if change == 'duplicate': rows[1] = 's1,0,test,2.5'
    if change == 'count': rows.append('s3,0,test,3.5')
    (producer/'data.csv').write_text('id,measurement,split,value\n'+'\n'.join(rows)+'\n')
    write_json(producer/'schema.json', units)
    check = {'id': 'raw-data', 'kind': 'data_contract', 'source': 'data.csv', 'units_file': 'schema.json',
        'identity_columns': ['id', 'measurement'], 'columns': {
            'id': {'type': 'string', 'nullable': False}, 'split': {'type': 'string', 'nullable': False},
            'measurement': {'type': 'integer', 'nullable': False, 'unit': 'dimensionless'},
            'value': {'type': 'number', 'nullable': False, 'unit': 'kg'}},
        'split': {'column': 'split', 'identity_columns': ['id'], 'expected_counts': {'train': 1, 'test': 1}}}
    result = check_contract(contract(check), producer, verifier)
    assert result['verification_status'] == ('accepted' if problem is None else 'rejected')
    if problem: assert problem in {issue['check'] for issue in result['checks'][0]['issues']}
    else:
        # Changing the actual metadata invalidates admission on reread.
        units['units']['value'] = 'g'; write_json(producer/'schema.json', units)
        assert check_contract(contract(check), producer, verifier)['verification_status'] == 'rejected'


@pytest.mark.parametrize('identity_columns', [['id'], ['measurement']], ids=['row-identity', 'split-identity-only'])
@pytest.mark.parametrize('source', ['data.csv', 'data.json'])
def test_raw_data_contract_rejects_whitespace_only_sample_identities(workspaces, source, identity_columns):
    producer, verifier = workspaces
    def write_samples(*samples):
        rows = [{'id': sample, 'measurement': index, 'split': split, 'note': ' '}
                for index, (sample, split) in enumerate(samples)]
        if source.endswith('.json'): write_json(producer/source, rows)
        else: (producer/source).write_text('id,measurement,split,note\n' + ''.join(
            ','.join(map(str, row.values()))+'\n' for row in rows))
    write_json(producer/'units.json', {'units': {'measurement': 'dimensionless'}})
    check = {'id': 'raw-data', 'kind': 'data_contract', 'source': source, 'units_file': 'units.json',
        'identity_columns': identity_columns, 'columns': {
            'id': {'type': 'string', 'nullable': False}, 'split': {'type': 'string', 'nullable': False},
            'measurement': {'type': 'integer', 'nullable': False, 'unit': 'dimensionless'},
            'note': {'type': 'string', 'nullable': False}},
        'split': {'column': 'split', 'identity_columns': ['id'], 'expected_counts': {'train': 1, 'test': 1}}}
    write_samples((' ', 'train'), ('  ', 'test'))
    rejected = check_contract(contract(check), producer, verifier)
    assert rejected['verification_status'] == 'rejected', rejected
    assert [issue for issue in rejected['checks'][0]['issues'] if issue['check'] == 'missing_value'] == [
        {'check': 'missing_value', 'row': 0, 'column': 'id'}, {'check': 'missing_value', 'row': 1, 'column': 'id'}]
    # Padding around a real identity stays part of it, and other text columns may be blank.
    write_samples(('s1', 'train'), (' s1', 'test'))
    accepted = check_contract(contract(check), producer, verifier)
    assert accepted['verification_status'] == 'accepted', accepted


def test_json_raw_schema_preserves_large_integer_identities_and_nullable_values(workspaces):
    producer, verifier = workspaces
    write_json(producer/'data.json', [
        {'id': 9007199254740992, 'split': 'train', 'value': None},
        {'id': 9007199254740993, 'split': 'test', 'value': 2.5}])
    write_json(producer/'units.json', {'units': {'id': 'dimensionless', 'value': 'kg'}})
    check = {'id': 'json-schema', 'kind': 'data_contract', 'source': 'data.json', 'units_file': 'units.json',
        'columns': {'id': {'type': 'integer', 'nullable': False, 'unit': 'dimensionless'},
            'split': {'type': 'string', 'nullable': False}, 'value': {'type': 'number', 'nullable': True, 'unit': 'kg'}},
        'identity_columns': ['id'], 'split': {'column': 'split', 'identity_columns': ['id'],
                                            'expected_counts': {'train': 1, 'test': 1}}}
    observed = check_contract(contract(check), producer, verifier)
    assert observed['verification_status'] == 'accepted', observed
    assert observed['checks'][0]['nullable_counts'] == {'value': 1}
    records = json.loads((producer/'data.json').read_text()); records[1]['value'] = True
    write_json(producer/'data.json', records)
    rejected = check_contract(contract(check), producer, verifier)
    assert rejected['verification_status'] == 'rejected'
    assert rejected['checks'][0]['issues'][0]['check'] == 'column_type'


def _json_data_contract(source='data.json', units_file='units.json', **options):
    return {'id': 'json-duplicate-keys', 'kind': 'data_contract', 'source': source, 'units_file': units_file,
        'columns': {'id': {'type': 'string', 'nullable': False},
                    'measurement': {'type': 'integer', 'nullable': False, 'unit': 'dimensionless'},
                    'split': {'type': 'string', 'nullable': False},
                    'value': {'type': 'number', 'nullable': True, 'unit': 'kg'}},
        'identity_columns': ['id', 'measurement'],
        'split': {'column': 'split', 'identity_columns': ['id'], 'expected_counts': {'train': 1}}, **options}


@pytest.mark.parametrize('source', ['data.csv', 'data.json'])
@pytest.mark.parametrize('split_identity', [['split'], ['id', 'split'], ['split', 'id']])
def test_data_contract_rejects_partition_column_in_disjoint_sample_identity(
        workspaces, source, split_identity):
    producer, verifier = workspaces
    records = [
        {'id': 's1', 'measurement': 0, 'split': 'train', 'value': 1},
        {'id': 's1', 'measurement': 1, 'split': 'test', 'value': 2},
    ]
    path = producer / source
    if source.endswith('.csv'):
        path.write_text('id,measurement,split,value\ns1,0,train,1\ns1,1,test,2\n')
    else:
        write_json(path, records)
    write_json(producer / 'units.json', {'units': {'measurement': 'dimensionless', 'value': 'kg'}})
    check = _json_data_contract(source=source, split={
        'column': 'split', 'identity_columns': split_identity,
        'expected_counts': {'train': 1, 'test': 1}})
    configured = contract(check)
    snapshot = deepcopy(configured)
    data_before = path.read_bytes()

    with pytest.raises(ValueError, match='Split identity columns must not include the split column'):
        check_contract(configured, producer, verifier)
    assert configured == snapshot
    assert path.read_bytes() == data_before

    # The declared sample identity, independent of the partition, still detects
    # the same sample in both partitions despite distinct measurement IDs.
    valid = deepcopy(configured)
    valid['checks'][0]['split']['identity_columns'] = ['id']
    result = check_contract(valid, producer, verifier)
    assert result['verification_status'] == 'rejected'
    assert 'split_leakage' in {issue['check'] for issue in result['checks'][0]['issues']}

    # Composite identities independent of partition remain legitimate: these
    # two measurements are distinct units when the contract declares them so.
    valid['checks'][0]['split']['identity_columns'] = ['id', 'measurement']
    assert check_contract(valid, producer, verifier)['verification_status'] == 'accepted'


@pytest.mark.parametrize('label,record,expected_key', [
    ('conflicting identity', '{"id":"s1","id":"s2","measurement":0,"split":"train","value":1}', 'id'),
    ('equal measurement', '{"id":"s1","measurement":0,"measurement":0,"split":"train","value":1}', 'measurement'),
    ('escaped equivalent identity', '{"\\u0069d":"s1","id":"s1","measurement":0,"split":"train","value":1}', 'id'),
])
def test_json_data_contract_rejects_duplicate_decoded_dataset_keys_without_changing_bytes(workspaces, label, record, expected_key):
    producer, verifier = workspaces
    (producer / 'data.json').write_text('[' + record + ']')
    write_json(producer / 'units.json', {'units': {'measurement': 'dimensionless', 'value': 'kg'}})
    before = {path: path.read_bytes() for path in (producer / 'data.json', producer / 'units.json')}

    result = check_contract(contract(_json_data_contract()), producer, verifier)

    assert result['verification_status'] == 'rejected', label
    assert result['checks'][0]['status'] == 'rejected'
    assert expected_key in result['checks'][0]['reason']
    assert 'duplicate' in result['checks'][0]['reason'].lower()
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize('record', [
    '{"id":"s1","measurement":0,"split":"train","value":1,"ignored":{"nested":1,"nested":1}}',
    '{"id":"s1","measurement":0,"split":"train","value":1,"ignored":[{"nested":1,"nested":1}]}',
])
def test_json_data_contract_rejects_nested_duplicate_keys_in_ignored_values(workspaces, record):
    producer, verifier = workspaces
    (producer / 'data.json').write_text('[' + record + ']')
    write_json(producer / 'units.json', {'units': {'measurement': 'dimensionless', 'value': 'kg'}})

    result = check_contract(contract(_json_data_contract(allow_extra_columns=True)), producer, verifier)

    assert result['verification_status'] == 'rejected'
    assert 'nested' in result['checks'][0]['reason']


@pytest.mark.parametrize('source,units', [
    ('data.json', '{"units":{"measurement":"dimensionless","value":"kg"},"units":{"measurement":"dimensionless","value":"kg"}}'),
    ('data.json', '{"units":{"measurement":"dimensionless","value":"kg","value":"kg"}}'),
    ('data.csv', '{"units":{"measurement":"dimensionless","value":"kg"},"units":{"measurement":"dimensionless","value":"kg"}}'),
    ('data.csv', '{"units":{"measurement":"dimensionless","value":"kg","value":"kg"}}'),
])
def test_data_contract_rejects_duplicate_outer_or_inner_units_keys_for_json_and_csv(workspaces, source, units):
    producer, verifier = workspaces
    if source.endswith('.json'):
        (producer / source).write_text('[{"id":"s1","measurement":0,"split":"train","value":1}]')
    else:
        (producer / source).write_text('id,measurement,split,value\ns1,0,train,1\n')
    (producer / 'units.json').write_text(units)

    result = check_contract(contract(_json_data_contract(source=source)), producer, verifier)

    assert result['verification_status'] == 'rejected'
    assert 'Duplicate JSON object key' in result['checks'][0]['reason']


def test_json_data_contract_accepts_independent_objects_reusing_column_names(workspaces):
    producer, verifier = workspaces
    (producer / 'data.json').write_text(
        '[{"id":"s1","measurement":0,"split":"train","value":1},'
        '{"id":"s2","measurement":0,"split":"train","value":2}]')
    write_json(producer / 'units.json', {'units': {'measurement': 'dimensionless', 'value': 'kg'}})
    check = _json_data_contract()
    check['split']['expected_counts'] = {'train': 2}

    result = check_contract(contract(check), producer, verifier)

    assert result['verification_status'] == 'accepted', result


@pytest.mark.parametrize('target', ['data.json', 'units.json'])
def test_data_contract_malformed_json_remains_inconclusive(workspaces, target):
    producer, verifier = workspaces
    (producer / 'data.json').write_text('[{"id":"s1","measurement":0,"split":"train","value":1}]')
    write_json(producer / 'units.json', {'units': {'measurement': 'dimensionless', 'value': 'kg'}})
    (producer / target).write_text('{malformed')

    result = check_contract(contract(_json_data_contract()), producer, verifier)

    assert result['verification_status'] == 'inconclusive'
    assert result['checks'][0]['status'] == 'inconclusive'


def test_duplicate_data_contract_rejection_preserves_neighboring_check_results(workspaces):
    producer, verifier = workspaces
    for directory in workspaces:
        write_json(directory / 'metrics.json', {'score': 4})
    (producer / 'data.json').write_text('[{"id":"s1","id":"s2","measurement":0,"split":"train","value":1}]')
    write_json(producer / 'units.json', {'units': {'measurement': 'dimensionless', 'value': 'kg'}})

    result = check_contract(contract(numeric(), _json_data_contract()), producer, verifier)

    assert result['verification_status'] == 'rejected'
    assert [check['status'] for check in result['checks']] == ['accepted', 'rejected']
    assert result['checks'][0]['kind'] == 'numeric_compare'
    assert 'Duplicate JSON object key' in result['checks'][1]['reason']


def test_raw_contract_retains_total_failures_with_bounded_diagnostics(workspaces):
    producer, verifier = workspaces
    (producer/'data.csv').write_text('id,split,value\n'+'same,train,invalid\n'*1000)
    write_json(producer/'units.json', {'units': {'value': 'kg'}})
    check = {'id': 'bounded-issues', 'kind': 'data_contract', 'source': 'data.csv', 'units_file': 'units.json',
        'columns': {'id': {'type': 'string', 'nullable': False}, 'split': {'type': 'string', 'nullable': False},
                    'value': {'type': 'number', 'nullable': False, 'unit': 'kg'}},
        'identity_columns': ['id'], 'split': {'column': 'split', 'identity_columns': ['id'], 'expected_counts': {'train': 1000}}}
    observed = check_contract(contract(check), producer, verifier)
    assert observed['verification_status'] == 'rejected'
    result = observed['checks'][0]
    assert result['row_count'] == 1000 and result['issue_count'] == 1999
    assert result['issues_truncated'] and len(result['issues']) == 200


def test_actual_numeric_files_are_compared_with_pointer_receipts(workspaces):
    producer, verifier = workspaces
    write_json(producer / 'metrics.json', {'score': 7, 'results': [{'accuracy': .75}]})
    write_json(verifier / 'metrics.json', {'score': 7, 'results': [{'accuracy': .75}]})
    result = check_contract(contract(numeric()), producer, verifier)
    assert result['verification_status'] == 'accepted'
    receipt = result['checks'][0]
    assert receipt['comparison_count'] == 2
    assert receipt['comparisons'][0]['pointer'] == '/results/0/accuracy'
    assert receipt['comparisons'][0]['original'] == receipt['comparisons'][0]['repeated'] == .75
    assert 'implementation independence' in receipt['verification_scope']


@pytest.mark.parametrize('duplicate_side', ['producer', 'verifier'])
def test_numeric_compare_rejects_conflicting_duplicate_metric_keys_in_either_artifact(workspaces, duplicate_side):
    producer, verifier = workspaces
    duplicate = '{"metric":999,"metric":1}'
    (producer / 'metrics.json').write_text(duplicate if duplicate_side == 'producer' else '{"metric":1}')
    (verifier / 'metrics.json').write_text(duplicate if duplicate_side == 'verifier' else '{"metric":1}')

    result = check_contract(contract(numeric()), producer, verifier)

    assert result['verification_status'] == 'rejected'
    assert result['checks'][0]['status'] == 'rejected'
    assert 'metric' in result['checks'][0]['reason']
    assert 'numeric_compare' in result['checks'][0]['verification_scope']


@pytest.mark.parametrize('duplicate_side', ['producer', 'verifier'])
def test_numeric_compare_rejects_nested_escaped_duplicate_keys_outside_selected_pointer(workspaces, duplicate_side):
    producer, verifier = workspaces
    duplicate = '{"metric":1,"ignored":{"nested":1,"\\u006eested":2}}'
    valid = '{"metric":1,"ignored":{"nested":1}}'
    (producer / 'metrics.json').write_text(duplicate if duplicate_side == 'producer' else valid)
    (verifier / 'metrics.json').write_text(duplicate if duplicate_side == 'verifier' else valid)

    result = check_contract(contract(numeric(pointers=['/metric'])), producer, verifier)

    assert result['verification_status'] == 'rejected'
    assert result['checks'][0]['status'] == 'rejected'
    assert 'nested' in result['checks'][0]['reason']
    assert 'numeric_compare' in result['checks'][0]['verification_scope']


def test_editing_an_actual_repeat_changes_current_verdict(workspaces):
    producer, verifier = workspaces
    write_json(producer / 'metrics.json', {'score': 10})
    write_json(verifier / 'metrics.json', {'score': 10})
    checks = contract(numeric())
    assert check_contract(checks, producer, verifier)['verification_status'] == 'accepted'
    write_json(verifier / 'metrics.json', {'score': 11})
    result = check_contract(checks, producer, verifier)
    assert result['verification_status'] == 'rejected'
    assert result['checks'][0]['comparisons'][0]['absolute_difference'] == 1
    write_json(verifier / 'metrics.json', {'score': 10})
    assert check_contract(checks, producer, verifier)['verification_status'] == 'accepted'


def test_pointer_scope_is_explicit_and_tolerance_is_actual(workspaces):
    producer, verifier = workspaces
    write_json(producer / 'metrics.json', {'accuracy': .8, 'duration': 2})
    write_json(verifier / 'metrics.json', {'accuracy': .8001, 'duration': 8})
    scoped = contract(numeric(pointers=['/accuracy'], absolute_tolerance=.0002))
    assert check_contract(scoped, producer, verifier)['verification_status'] == 'accepted'
    assert check_contract(contract(numeric()), producer, verifier)['verification_status'] == 'rejected'


def test_json_pointer_escapes_and_scalar_roots_are_actual(workspaces):
    producer, verifier = workspaces
    for directory in workspaces:
        write_json(directory / 'metrics.json', {'a/b': {'~key': 4}})
    assert check_contract(contract(numeric(pointers=['/a~1b/~0key'])), producer, verifier)['verification_status'] == 'accepted'
    for directory in workspaces:
        write_json(directory / 'metrics.json', 4)
    assert check_contract(contract(numeric(pointers=[''])), producer, verifier)['verification_status'] == 'accepted'


@pytest.mark.parametrize('measurement', [float('nan'), float('inf'), -float('inf')])
def test_selected_nonfinite_measurements_are_rejected(workspaces, measurement):
    producer, verifier = workspaces
    write_json(producer / 'metrics.json', {'score': measurement})
    write_json(verifier / 'metrics.json', {'score': 4})
    result = check_contract(contract(numeric(pointers=['/score'])), producer, verifier)
    assert result['verification_status'] == 'rejected'
    assert not result['checks'][0]['comparisons'][0]['finite_in_both']
    json.dumps(result, allow_nan=False)


def test_missing_file_or_selected_value_is_inconclusive(workspaces):
    producer, verifier = workspaces
    write_json(producer / 'metrics.json', {'score': 4})
    assert check_contract(contract(numeric()), producer, verifier)['verification_status'] == 'inconclusive'
    write_json(verifier / 'metrics.json', {'other': 4})
    result = check_contract(contract(numeric(pointers=['/score'])), producer, verifier)
    assert result['verification_status'] == 'inconclusive'
    assert not result['checks'][0]['comparisons'][0]['present_in_both']


def test_definite_difference_takes_priority_over_unavailable_evidence(workspaces):
    producer, verifier = workspaces
    write_json(producer / 'metrics.json', {'score': 4, 'missing': 1})
    write_json(verifier / 'metrics.json', {'score': 5})
    result = check_contract(contract(numeric(pointers=['/score', '/missing'])), producer, verifier)
    assert result['verification_status'] == 'rejected'
    assert {receipt['status'] for receipt in result['checks'][0]['comparisons']} == {'rejected', 'inconclusive'}


@pytest.mark.parametrize('content', ['{invalid', '', 'null', '"no result"'])
def test_invalid_or_empty_numeric_artifacts_are_not_accepted(workspaces, content):
    producer, verifier = workspaces
    (producer / 'metrics.json').write_text(content)
    write_json(verifier / 'metrics.json', {'score': 4})
    assert check_contract(contract(numeric(pointers=['/score'])), producer, verifier)['verification_status'] == 'inconclusive'


def test_byte_comparison_reads_actual_full_files_beyond_first_chunk(workspaces):
    producer, verifier = workspaces
    source = b'a' * 140000
    (producer / 'result.bin').write_bytes(source)
    (verifier / 'result.bin').write_bytes(source)
    checks = contract({'id': 'bytes', 'kind': 'byte_compare', 'source': 'result.bin', 'repeat': 'result.bin'})
    assert check_contract(checks, producer, verifier)['verification_status'] == 'accepted'
    (verifier / 'result.bin').write_bytes(source[:-1] + b'b')
    result = check_contract(checks, producer, verifier)
    assert result['verification_status'] == 'rejected'
    assert result['checks'][0]['first_difference_offset'] == 139999
    assert result['checks'][0]['source_bytes'] == result['checks'][0]['repeat_bytes'] == 140000
    assert result['checks'][0]['full_files_read']


def test_byte_length_and_empty_artifacts_have_correct_verdict(workspaces):
    producer, verifier = workspaces
    checks = contract({'id': 'bytes', 'kind': 'byte_compare', 'source': 'result.bin', 'repeat': 'result.bin'})
    (producer / 'result.bin').write_bytes(b'ab')
    (verifier / 'result.bin').write_bytes(b'abc')
    assert check_contract(checks, producer, verifier)['verification_status'] == 'rejected'
    (producer / 'result.bin').write_bytes(b'')
    (verifier / 'result.bin').write_bytes(b'')
    assert check_contract(checks, producer, verifier)['verification_status'] == 'inconclusive'


def csv_check(kind='csv_coverage', **options):
    return {'id': 'matrix', 'kind': kind, 'source': 'observations.csv',
            'required_columns': ['dataset', 'seed', 'subject', 'method', 'score'],
            'unique_by': ['dataset', 'seed', 'subject', 'method'], 'numeric_columns': ['seed', 'score'],
            'expected': [{'dataset': 'D', 'seed': 0, 'subject': 'p1', 'method': 'A'},
                         {'dataset': 'D', 'seed': 0, 'subject': 'p2', 'method': 'A'}], **options}


def test_csv_integrity_rejects_whitespace_only_unit_ids(workspaces):
    producer, verifier = workspaces
    source = producer / 'observations.csv'
    check = csv_check(kind='csv_integrity', required_columns=['id', 'score'],
                      unique_by=['id'], numeric_columns=['score'], expected=None)
    source.write_text('id,score\n ,0.2\n\t,0.3\n')
    result = check_contract(contract(check), producer, verifier)
    assert result['verification_status'] == 'rejected'
    assert result['checks'][0]['unique_units'] == 0
    assert result['checks'][0]['issues'] == [
        {'check': 'nonempty_required_value', 'row': i, 'column': 'id'} for i in (0, 1)
    ]

    # A nonblank identifier retains its exact spelling.
    source.write_text('id,score\na,0.2\n a ,0.3\n')
    assert check_contract(contract(check), producer, verifier)['verification_status'] == 'accepted'


def test_csv_coverage_excludes_incomplete_composite_identity(workspaces):
    producer, verifier = workspaces
    (producer / 'observations.csv').write_text('dataset,seed,subject,method,score\nD,0,p1,A,.2\nD,0,  ,A,.4\n')
    result = check_contract(contract(csv_check()), producer, verifier)
    assert result['verification_status'] == 'rejected'
    report = result['checks'][0]
    assert report['unique_units'] == 1
    assert report['missing'] == [csv_check()['expected'][1]]
    assert report['unexpected'] == []
    assert {'check': 'nonempty_required_value', 'row': 1, 'column': 'subject'} in report['issues']


def test_csv_checks_actual_composite_units_and_full_expected_matrix(workspaces):
    producer, verifier = workspaces
    (producer / 'observations.csv').write_text('dataset,seed,subject,method,score\nD,0,p1,A,.2\nD,0,p2,A,.4\n')
    result = check_contract(contract(csv_check()), producer, verifier)
    assert result['verification_status'] == 'accepted'
    assert result['checks'][0]['unique_units'] == 2
    assert result['checks'][0]['row_count'] == 2
    assert 'not a training-replication' in result['checks'][0]['verification_scope']


@pytest.mark.parametrize('body,problem', [
    ('D,0,p1,A,.2\n', 'missing'),
    ('D,0,p1,A,.2\nD,0,p1,A,.3\n', 'unique_statistical_unit'),
    ('D,0,p1,B,.2\nD,0,p2,A,.4\n', 'unexpected'),
    ('D,0,p1,A,nan\nD,0,p2,A,.4\n', 'finite_numeric'),
])
def test_csv_missing_duplicate_incompatible_and_nonfinite_are_rejected(workspaces, body, problem):
    producer, verifier = workspaces
    (producer / 'observations.csv').write_text('dataset,seed,subject,method,score\n' + body)
    result = check_contract(contract(csv_check()), producer, verifier)
    assert result['verification_status'] == 'rejected'
    assert problem in json.dumps(result)


def test_csv_coverage_checks_labels_beyond_unit_keys(workspaces):
    producer, verifier = workspaces
    (producer / 'observations.csv').write_text('dataset,seed,subject,method,score\nD,0,p1,B,.2\nD,0,p2,A,.4\n')
    check = csv_check(unique_by=['dataset', 'seed', 'subject'])
    result = check_contract(contract(check), producer, verifier)
    assert result['verification_status'] == 'rejected'
    assert result['checks'][0]['incompatible'][0]['column'] == 'method'


def test_csv_integrity_can_target_actual_verifier_output(workspaces):
    producer, verifier = workspaces
    (verifier / 'observations.csv').write_text('dataset,seed,subject,method,score\nD,0,p1,A,.2\nD,0,p2,A,.4\n')
    check = csv_check(kind='csv_integrity', workspace='verifier')
    assert check_contract(contract(check), producer, verifier)['verification_status'] == 'accepted'


def test_csv_numeric_identity_preserves_large_integers(workspaces):
    producer, verifier = workspaces
    csv_path = producer / 'observations.csv'
    first = 1700000000000000000
    second = first + 1
    check = csv_check(required_columns=['tick_ns', 'score'], unique_by=['tick_ns'],
                      numeric_columns=['tick_ns', 'score'],
                      expected=[{'tick_ns': first, 'score': 0.5}, {'tick_ns': second, 'score': 0.6}])
    csv_path.write_text(f'tick_ns,score\n{first},0.5\n{second},0.6\n')
    result = check_contract(contract(check), producer, verifier)
    assert result['verification_status'] == 'accepted'
    assert result['checks'][0]['unique_units'] == 2

    csv_path.write_text(f'tick_ns,score\n{first},0.5\n{first}.0,0.6\n')
    result = check_contract(contract(check), producer, verifier)
    assert result['verification_status'] == 'rejected'
    assert result['checks'][0]['unique_units'] == 1
    assert 'unique_statistical_unit' in json.dumps(result)


def paired_check(**options):
    return {'id': 'paired', 'kind': 'paired_recompute', 'source': 'paired.csv', 'results': 'metrics.json',
            'unit_column': 'patient', 'baseline_column': 'baseline', 'candidate_column': 'candidate',
            'direction': 'lower', 'absolute_tolerance': 1e-12, 'relative_tolerance': 0,
            'fields': {field: '/' + field for field in ['baseline_mean', 'candidate_mean', 'improvement', 'unit_count', 'observation_count']},
            **options}


def paired_files(producer):
    (producer / 'paired.csv').write_text('patient,baseline,candidate\np1,10,7\np1,10,9\np2,6,5\np3,8,4\n')
    actual = {'baseline_mean': 8, 'candidate_mean': 17 / 3, 'improvement': 7 / 3,
              'unit_count': 3, 'observation_count': 4}
    write_json(producer / 'metrics.json', actual)
    return actual


@pytest.mark.parametrize('suffix', [',', ', ', ',  ', ',\t', ',\u2003', ''])
def test_paired_unit_id_required_for_analysis(workspaces, suffix):
    producer, _ = workspaces
    source = producer / 'paired.csv'
    source.write_text(f'baseline,candidate,patient\n1,0,p1\n1,0{suffix}\n')
    with pytest.raises(ValueError, match='pairing identity' if suffix else 'width differs'):
        paired_csv(source, unit_column='patient', baseline_column='baseline', candidate_column='candidate')


@pytest.mark.parametrize('suffix', [',', ', ', ',  ', ',\t', ',\u2003', ''])
def test_paired_unit_id_required_for_recompute(workspaces, suffix):
    producer, verifier = workspaces
    (producer / 'paired.csv').write_text(f'baseline,candidate,patient\n1,0,p1\n1,0{suffix}\n')
    write_json(producer / 'metrics.json', {'baseline_mean': 1, 'candidate_mean': 0, 'improvement': 1,
                                          'unit_count': 2, 'observation_count': 2})
    result = check_contract(contract(paired_check()), producer, verifier)
    assert result['verification_status'] == 'rejected'
    assert {'row': 1, 'problem': 'Missing statistical unit identity'} in result['checks'][0]['issues']


def test_paired_unit_ids_preserve_distinct_text(workspaces):
    producer, verifier = workspaces
    source = producer / 'paired.csv'
    source.write_text('patient,baseline,candidate\n0,1,0\n001,2,0\n1,3,0\na b,4,0\n a b ,5,0\n')
    result = paired_csv(source, unit_column='patient', baseline_column='baseline', candidate_column='candidate',
                        bootstrap_samples=100)
    assert result['unit_count'] == 5
    assert result['improvement'] == 3
    write_json(producer / 'metrics.json', result)
    assert check_contract(contract(paired_check()), producer, verifier)['verification_status'] == 'accepted'


def test_paired_arithmetic_reanalysis_uses_units_not_row_replication(workspaces):
    producer, verifier = workspaces
    paired_files(producer)
    result = check_contract(contract(paired_check()), producer, verifier)
    assert result['verification_status'] == 'accepted'
    actual = result['checks'][0]
    assert actual['measured']['unit_count'] == 3 and actual['measured']['observation_count'] == 4
    assert actual['measured']['baseline_mean'] == 8
    assert actual['measured']['improvement'] == pytest.approx(7 / 3)
    assert 'ci_low' not in actual['measured']
    assert 'no experiment rerun' in actual['verification_scope']


def test_paired_expected_numerical_result_cannot_be_fabricated(workspaces):
    producer, verifier = workspaces
    actual = paired_files(producer)
    actual['unit_count'] = 4
    actual['improvement'] = 99
    write_json(producer / 'metrics.json', actual)
    result = check_contract(contract(paired_check()), producer, verifier)
    assert result['verification_status'] == 'rejected'
    assert next(receipt for receipt in result['checks'][0]['comparisons'] if receipt['field'] == 'unit_count')['recomputed'] == 3


def test_paired_recompute_rejects_false_sample_counts_with_absolute_tolerance(workspaces):
    producer, verifier = workspaces
    (producer / 'paired.csv').write_text('patient,baseline,candidate\na,10,9\nb,10,9\n')
    actual = {'baseline_mean': 10, 'candidate_mean': 9, 'improvement': 1,
              'unit_count': 3, 'observation_count': 3}
    write_json(producer / 'metrics.json', actual)
    check = contract(paired_check(absolute_tolerance=1))

    result = check_contract(check, producer, verifier)
    assert result['verification_status'] == 'rejected'
    receipts = {receipt['field']: receipt for receipt in result['checks'][0]['comparisons']}
    assert receipts['unit_count']['status'] == receipts['observation_count']['status'] == 'rejected'

    actual.update(unit_count=2, observation_count=2)
    write_json(producer / 'metrics.json', actual)
    assert check_contract(check, producer, verifier)['verification_status'] == 'accepted'


@pytest.mark.parametrize('field', ['unit_count', 'observation_count'])
@pytest.mark.parametrize('claimed,absolute,relative', [
    (3, 1, 0), (3, 0, .5), (2.5, 1, 0), (-1, 3, 0),
    (True, 1, 0), (10**400, 1, 0),
])
def test_paired_recompute_counts_are_exact_even_with_score_tolerance(workspaces, field, claimed, absolute, relative):
    producer, verifier = workspaces
    (producer / 'paired.csv').write_text('patient,baseline,candidate\np1,10,8\np2,6,4\n')
    actual = {'baseline_mean': 8, 'candidate_mean': 6, 'improvement': 2,
              'unit_count': 2, 'observation_count': 2}
    actual[field] = claimed
    write_json(producer / 'metrics.json', actual)

    result = check_contract(contract(paired_check(absolute_tolerance=absolute, relative_tolerance=relative)),
                            producer, verifier)

    assert result['verification_status'] == 'rejected'
    receipts = {receipt['field']: receipt for receipt in result['checks'][0]['comparisons']}
    assert receipts[field]['status'] == 'rejected'
    assert receipts[field]['original'] == claimed
    assert receipts[field]['recomputed'] == 2
    assert receipts[field]['matches'] is False
    assert receipts[field]['absolute_tolerance'] == receipts[field]['relative_tolerance'] == 0
    assert all(receipt['status'] == 'accepted' for name, receipt in receipts.items() if name != field)


@pytest.mark.parametrize('absolute,relative', [(0.1, 0), (0, .02)])
def test_paired_recompute_exact_counts_preserve_score_tolerances(workspaces, absolute, relative):
    producer, verifier = workspaces
    (producer / 'paired.csv').write_text('patient,baseline,candidate\np1,10.1,7.1\np2,6.2,5.2\n')
    write_json(producer / 'metrics.json', {'baseline_mean': 8.2, 'candidate_mean': 6.15,
                                           'improvement': 2, 'unit_count': 2, 'observation_count': 2.0})
    result = check_contract(contract(paired_check(absolute_tolerance=absolute, relative_tolerance=relative)),
                            producer, verifier)

    assert result['verification_status'] == 'accepted'
    receipts = {receipt['field']: receipt for receipt in result['checks'][0]['comparisons']}
    assert receipts['baseline_mean']['original'] != receipts['baseline_mean']['recomputed']
    assert receipts['baseline_mean']['absolute_tolerance'] == absolute
    assert receipts['baseline_mean']['relative_tolerance'] == relative
    for field in ('unit_count', 'observation_count'):
        assert receipts[field]['matches'] is True
        assert receipts[field]['absolute_tolerance'] == receipts[field]['relative_tolerance'] == 0


def test_paired_recompute_rejects_boolean_equal_to_actual_count(workspaces):
    producer, verifier = workspaces
    (producer / 'paired.csv').write_text('patient,baseline,candidate\np1,10,8\n')
    write_json(producer / 'metrics.json', {'baseline_mean': 10, 'candidate_mean': 8, 'improvement': 2,
                                           'unit_count': True, 'observation_count': 1})
    result = check_contract(contract(paired_check()), producer, verifier)

    assert result['verification_status'] == 'rejected'
    receipt = next(entry for entry in result['checks'][0]['comparisons'] if entry['field'] == 'unit_count')
    assert receipt['status'] == 'rejected'
    assert receipt['matches'] is False


def test_paired_recompute_missing_count_remains_inconclusive(workspaces):
    producer, verifier = workspaces
    actual = paired_files(producer)
    del actual['unit_count']
    write_json(producer / 'metrics.json', actual)

    result = check_contract(contract(paired_check(absolute_tolerance=1)), producer, verifier)

    assert result['verification_status'] == 'inconclusive'
    receipt = next(entry for entry in result['checks'][0]['comparisons'] if entry['field'] == 'unit_count')
    assert receipt['present'] is False
    assert receipt['status'] == 'inconclusive'


@pytest.mark.parametrize('label,record,expected_key', [
    ('conflicting selected metric', '{"baseline_mean":999,"baseline_mean":8,"candidate_mean":5.666666666666667,"improvement":2.3333333333333335,"unit_count":3,"observation_count":4}', 'baseline_mean'),
    ('equal selected metric', '{"baseline_mean":8,"baseline_mean":8,"candidate_mean":5.666666666666667,"improvement":2.3333333333333335,"unit_count":3,"observation_count":4}', 'baseline_mean'),
    ('escaped equivalent selected metric', '{"\\u0062aseline_mean":8,"baseline_mean":8,"candidate_mean":5.666666666666667,"improvement":2.3333333333333335,"unit_count":3,"observation_count":4}', 'baseline_mean'),
    ('nested unselected metric', '{"baseline_mean":8,"candidate_mean":5.666666666666667,"improvement":2.3333333333333335,"unit_count":3,"observation_count":4,"metadata":{"label":"first","label":"second"}}', 'label'),
])
def test_paired_recompute_rejects_ambiguous_result_keys_without_changing_files(workspaces, label, record, expected_key):
    producer, verifier = workspaces
    paired_files(producer)
    (producer / 'metrics.json').write_text(record)
    before = {path: path.read_bytes() for path in (producer / 'paired.csv', producer / 'metrics.json')}

    result = check_contract(contract(paired_check()), producer, verifier)

    assert result['verification_status'] == 'rejected', label
    assert result['checks'][0]['status'] == 'rejected'
    assert expected_key in result['checks'][0]['reason']
    assert 'paired recomputation' in result['checks'][0]['verification_scope'].lower()
    assert {path: path.read_bytes() for path in before} == before


def test_paired_recompute_rejects_ambiguous_nested_selected_result_key(workspaces):
    producer, verifier = workspaces
    paired_files(producer)
    fields = {field: '/summary/' + field for field in
              ['baseline_mean', 'candidate_mean', 'improvement', 'unit_count', 'observation_count']}
    (producer / 'metrics.json').write_text(
        '{"summary":{"baseline_mean":8,"baseline_mean":8,"candidate_mean":5.666666666666667,'
        '"improvement":2.3333333333333335,"unit_count":3,"observation_count":4}}')

    result = check_contract(contract(paired_check(fields=fields)), producer, verifier)

    assert result['verification_status'] == 'rejected'
    assert result['checks'][0]['status'] == 'rejected'
    assert 'baseline_mean' in result['checks'][0]['reason']


def test_paired_recompute_malformed_results_json_remains_inconclusive(workspaces):
    producer, verifier = workspaces
    paired_files(producer)
    (producer / 'metrics.json').write_text('{malformed')

    result = check_contract(contract(paired_check()), producer, verifier)

    assert result['verification_status'] == 'inconclusive'
    assert result['checks'][0]['status'] == 'inconclusive'


def test_paired_duplicate_result_rejection_preserves_neighboring_check_results(workspaces):
    producer, verifier = workspaces
    write_json(producer / 'neighbor.json', {'score': 4})
    write_json(verifier / 'neighbor.json', {'score': 4})
    paired_files(producer)
    (producer / 'metrics.json').write_text(
        '{"baseline_mean":999,"baseline_mean":8,"candidate_mean":5.666666666666667,'
        '"improvement":2.3333333333333335,"unit_count":3,"observation_count":4}')

    result = check_contract(contract(numeric(source='neighbor.json', repeat='neighbor.json'), paired_check()), producer, verifier)

    assert result['verification_status'] == 'rejected'
    assert [check['status'] for check in result['checks']] == ['accepted', 'rejected']
    assert result['checks'][0]['kind'] == 'numeric_compare'
    assert 'Duplicate JSON object key' in result['checks'][1]['reason']


def test_paired_ci_uses_explicit_actual_cluster_bootstrap(workspaces):
    producer, verifier = workspaces
    actual = paired_files(producer)
    # For three unit improvements [2,1,4], the empirical percentile bootstrap
    # support and its 95% endpoints are [1,4] at this fixed draw configuration.
    actual.update(ci_low=1, ci_high=4)
    write_json(producer / 'metrics.json', actual)
    check = paired_check(sampling={'confidence': .95, 'bootstrap_samples': 5000, 'seed': 0, 'independent_units': True})
    check['fields'].update(ci_low='/ci_low', ci_high='/ci_high')
    result = check_contract(contract(check), producer, verifier)
    assert result['verification_status'] == 'accepted', result
    assert result['checks'][0]['measured']['ci_low'] == 1
    assert result['checks'][0]['measured']['ci_high'] == 4


def test_paths_aliases_and_symlinks_cannot_grant_acceptance(workspaces):
    producer, verifier = workspaces
    write_json(producer / 'metrics.json', {'score': 4})
    assert check_contract(contract(numeric()), producer, producer)['verification_status'] == 'inconclusive'
    os.link(producer / 'metrics.json', verifier / 'metrics.json')
    assert check_contract(contract(numeric()), producer, verifier)['verification_status'] == 'inconclusive'
    (verifier / 'metrics.json').unlink()
    (verifier / 'metrics.json').symlink_to(producer / 'metrics.json')
    assert check_contract(contract(numeric()), producer, verifier)['verification_status'] == 'inconclusive'


def test_symlink_parent_escape_is_never_read(workspaces, tmp_path):
    producer, verifier = workspaces
    outside = tmp_path / 'outside'
    outside.mkdir()
    write_json(outside / 'metrics.json', {'score': 4})
    (producer / 'escape').symlink_to(outside, target_is_directory=True)
    write_json(verifier / 'metrics.json', {'score': 4})
    result = check_contract(contract(numeric(source='escape/metrics.json')), producer, verifier)
    assert result['verification_status'] == 'inconclusive'
    assert 'Symlink' in result['checks'][0]['reason']


def test_checks_never_modify_actual_inputs_or_write_artifacts(workspaces):
    producer, verifier = workspaces
    for directory in workspaces:
        write_json(directory / 'metrics.json', {'score': 4})
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for directory in workspaces for path in directory.iterdir()}
    check_contract(contract(numeric()), producer, verifier)
    after = {path: (path.read_bytes(), path.stat().st_mtime_ns) for directory in workspaces for path in directory.iterdir()}
    assert before == after


@pytest.mark.parametrize('path', ['../metrics.json', '/tmp/metrics.json', 'x/../metrics.json', 'x\\metrics.json', 'x//metrics.json'])
def test_unsafe_contract_paths_are_rejected(path):
    with pytest.raises(ValueError, match='safe relative'):
        validate_contract(contract(numeric(source=path)))


@pytest.mark.parametrize('value', [float('nan'), float('inf'), -1, True, '1e-6'])
def test_invalid_tolerances_cannot_silently_relax_contract(value):
    with pytest.raises(ValueError, match='finite|nonnegative'):
        validate_contract(contract(numeric(absolute_tolerance=value)))


def test_contract_has_no_vacuous_acceptance_or_generic_file_check():
    with pytest.raises(ValueError, match='meaningful'):
        validate_contract(contract())
    with pytest.raises(ValueError, match='Unsupported'):
        validate_contract(contract({'id': 'file', 'kind': 'file_exists', 'source': 'metrics.json'}))
    with pytest.raises(ValueError, match='unique'):
        validate_contract(contract(numeric(), numeric()))


def test_pairing_ci_and_expected_unit_contracts_are_explicit():
    paired = paired_check()
    paired['fields']['ci_low'] = '/ci_low'
    with pytest.raises(ValueError, match='explicit sampling'):
        validate_contract(contract(paired))
    paired = paired_check(sampling={'confidence': .95, 'bootstrap_samples': 5000, 'seed': 0})
    with pytest.raises(ValueError, match='independent_units'):
        validate_contract(contract(paired))
    expected = csv_check()
    expected['expected'].append(deepcopy(expected['expected'][0]))
    with pytest.raises(ValueError, match='duplicate statistical units'):
        validate_contract(contract(expected))


@pytest.mark.parametrize('change', [{'kind': []}, {'kind': {}}, {'ignored_requirement': 42}])
def test_invalid_or_unsupported_check_parameters_never_silently_pass(change):
    with pytest.raises(ValueError, match='Unsupported'):
        validate_contract(contract(numeric(**change)))


def test_comparison_missing_and_difference_checks_aggregate_without_vacuity(workspaces):
    producer, verifier = workspaces
    for directory in workspaces:
        write_json(directory / 'metrics.json', {'score': 4})
    missing = numeric(id='missing', repeat='missing.json')
    assert check_contract(contract(numeric(), missing), producer, verifier)['verification_status'] == 'inconclusive'
    write_json(verifier / 'metrics.json', {'score': 5})
    assert check_contract(contract(numeric(), missing), producer, verifier)['verification_status'] == 'rejected'


@pytest.mark.parametrize('body,status', [('a,0.5\n', 'accepted'), ('a,0.5\na,0.6\n', 'rejected')])
def test_csv_integrity_null_expected_matches_omitted_matrix(workspaces, body, status):
    producer, verifier = workspaces
    (producer / 'observations.csv').write_text('id,score\n' + body)
    check = csv_check(kind='csv_integrity', required_columns=['id', 'score'],
                      unique_by=['id'], numeric_columns=['score'])
    check.pop('expected')
    omitted = check_contract(contract(check), producer, verifier)
    check['expected'] = None
    explicit_null = check_contract(contract(check), producer, verifier)
    assert explicit_null == omitted
    assert explicit_null['verification_status'] == status
    assert explicit_null['checks'][0]['expected_cells'] == 0


@pytest.mark.parametrize('expected', [None, []])
def test_csv_coverage_still_requires_nonempty_expected_matrix(workspaces, expected):
    producer, verifier = workspaces
    with pytest.raises(ValueError, match='nonempty expected matrix'):
        check_contract(contract(csv_check(expected=expected)), producer, verifier)


def _nullable_csv_data_contract():
    return {
        'id': 'raw-data-csv', 'kind': 'data_contract', 'source': 'data.csv', 'units_file': 'units.json',
        'identity_columns': ['id', 'measurement'],
        'columns': {
            'id': {'type': 'string', 'nullable': False},
            'measurement': {'type': 'integer', 'nullable': False, 'unit': 'dimensionless'},
            'split': {'type': 'string', 'nullable': False},
            'value': {'type': 'number', 'nullable': True, 'unit': 'kg'},
        },
        'split': {'column': 'split', 'identity_columns': ['id'], 'expected_counts': {'train': 1, 'test': 1}},
    }


def test_raw_data_csv_contract_rejects_short_rows_and_unterminated_quotes(workspaces):
    producer, verifier = workspaces
    write_json(producer / 'units.json', {'units': {'measurement': 'dimensionless', 'value': 'kg'}})
    check = _nullable_csv_data_contract()

    # Short row omitting a trailing nullable field must be rejected as row_shape.
    (producer / 'data.csv').write_text('id,measurement,split,value\ns1,0,train,1\ns2,0,test\n')
    short_result = check_contract(contract(check), producer, verifier)
    assert short_result['verification_status'] == 'rejected'
    assert 'row_shape' in {entry['check'] for entry in short_result['checks'][0]['issues']}

    # Unterminated quoted field must not be accepted as a valid measurement.
    (producer / 'data.csv').write_text('id,measurement,split,value\ns1,0,train,1\ns2,0,test,"2')
    malformed_result = check_contract(contract(check), producer, verifier)
    assert malformed_result['verification_status'] in ('rejected', 'inconclusive')

    # Explicitly delimited empty nullable cell remains legal.
    (producer / 'data.csv').write_text('id,measurement,split,value\ns1,0,train,1\ns2,0,test,\n')
    empty_cell_result = check_contract(contract(check), producer, verifier)
    assert empty_cell_result['verification_status'] == 'accepted', empty_cell_result
    assert empty_cell_result['checks'][0]['nullable_counts'] == {'value': 1}

    # Properly closed quoted multiline field remains legal.
    (producer / 'data.csv').write_text('id,measurement,split,value\n"s1\nline2",0,train,1\ns2,0,test,2\n')
    multiline_result = check_contract(contract(check), producer, verifier)
    assert multiline_result['verification_status'] == 'accepted', multiline_result
