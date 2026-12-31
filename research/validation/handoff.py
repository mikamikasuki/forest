"""Editable, actual-file research handoff checks, with no execution or writes.

The worker owns distinct execution receipts and run/revision bindings. This
module reads the current files every time; it does not freeze artifacts, use
digests, run commands, certify independent implementations or endorse scientific
claims. A numerical comparison needs source (producer) and repeat (verifier).
CSV checks establish only their declared integrity/coverage scope. Paired
recomputation is arithmetic reanalysis, never an experiment reproduction.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
import csv
from decimal import Decimal, InvalidOperation
import json
import math
import os
from pathlib import Path, PurePosixPath

from research.validation.statistics import (compare_result_files, numeric_difference, numeric_isclose,
                                            paired_csv, paired_score, paired_unit_statistics)


KINDS = {'numeric_compare', 'byte_compare', 'csv_integrity', 'csv_coverage', 'paired_recompute', 'data_contract'}
PAIRED_FIELDS = {'baseline_mean', 'candidate_mean', 'improvement', 'unit_count', 'observation_count'}


def _text(value, label):
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
        raise ValueError(label + ' must be a nonempty string without control characters')
    return value


def _finite(value, label, *, nonnegative=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(label + ' must be a finite number')
    if nonnegative and value < 0:
        raise ValueError(label + ' must be nonnegative')
    return float(value)


def _relative(value, label):
    value = _text(value, label)
    parts = value.split('/')
    if '\\' in value or ':' in parts[0] or value.startswith('/') or any(part in {'', '.', '..'} for part in parts):
        raise ValueError(label + ' must be a safe relative file path')
    return str(PurePosixPath(value))


def _pointer(value):
    if not isinstance(value, str) or (value != '' and not value.startswith('/')) or any(ord(c) < 32 for c in value):
        raise ValueError('Selected measurements require explicit JSON pointers')
    for part in value[1:].split('/'):
        index = 0
        while index < len(part):
            if part[index] == '~':
                if index + 1 >= len(part) or part[index + 1] not in {'0', '1'}:
                    raise ValueError('JSON pointers require valid ~0/~1 escapes')
                index += 1
            index += 1
    return value


def _names(value, label, *, empty=False):
    if not isinstance(value, list) or (not value and not empty):
        raise ValueError(label + ' must be a nonempty array')
    result = [_text(item, label) for item in value]
    if len(set(result)) != len(result):
        raise ValueError(label + ' cannot contain duplicate names')
    return result


def _tolerances(check):
    # The normalized contract always contains both explicit effective values.
    check['absolute_tolerance'] = _finite(check.get('absolute_tolerance', 0), 'absolute_tolerance', nonnegative=True)
    check['relative_tolerance'] = _finite(check.get('relative_tolerance', 0), 'relative_tolerance', nonnegative=True)


def validate_contract(contract):
    """Return a normalized actual-file contract; invalid configuration raises.

    All checks have unique id/kind fields. Multiple checks of the same kind may
    target different actual artifacts. Supported forms:

    * numeric_compare: source, repeat, abs/relative tolerances, pointers optional.
    * byte_compare: source, repeat; full bytes, not fingerprints.
    * csv_integrity/coverage: source, workspace producer|verifier (producer by
      default), required_columns, unique_by, numeric_columns, expected optional
      list of cells. Coverage requires expected; expected cells contain every
      unique_by column and can assert additional labels or numeric values.
    * paired_recompute: source CSV, results producer JSON, unit/baseline/candidate
      columns, direction, fields={computed_field: JSON_pointer}, tolerances.
      Five mean/improvement/count fields are required. Counts must match exactly;
      tolerances apply only to continuous measurements. Optional sampling declares
      confidence, bootstrap_samples, seed, independent_units=true and requires
      ci_low/ci_high bindings. Without sampling, no CI is computed or accepted.
    """
    if not isinstance(contract, dict):
        raise ValueError('Verification contract must be an object')
    result = deepcopy(contract)
    if set(result) - {'producer_node_id', 'checks', 'description', 'version'}:
        raise ValueError('Unsupported verification contract fields')
    if 'description' in result:
        _text(result['description'], 'description')
    if 'version' in result and (isinstance(result['version'], bool) or result['version'] != 1):
        raise ValueError('Verification contract version must be 1')
    result['producer_node_id'] = _text(result.get('producer_node_id'), 'producer_node_id')
    checks = result.get('checks')
    if not isinstance(checks, list) or not checks:
        raise ValueError('Verification requires at least one meaningful check')
    seen = set()
    for check in checks:
        if not isinstance(check, dict):
            raise ValueError('Verification checks must be objects')
        identifier = _text(check.get('id'), 'Check id')
        if identifier in seen:
            raise ValueError('Verification check IDs must be unique')
        seen.add(identifier)
        kind = check.get('kind')
        if not isinstance(kind, str) or kind not in KINDS:
            raise ValueError('Unsupported verification check kind: ' + str(kind))
        common = {'id', 'kind', 'source', 'scope', 'description'}
        supported = {
            'numeric_compare': {'repeat', 'absolute_tolerance', 'relative_tolerance', 'pointers'},
            'byte_compare': {'repeat'},
            'csv_integrity': {'workspace', 'required_columns', 'unique_by', 'numeric_columns', 'expected'},
            'csv_coverage': {'workspace', 'required_columns', 'unique_by', 'numeric_columns', 'expected'},
            'paired_recompute': {'results', 'unit_column', 'baseline_column', 'candidate_column',
                                 'direction', 'fields', 'sampling', 'absolute_tolerance', 'relative_tolerance'},
            'data_contract': {'columns', 'identity_columns', 'units_file', 'split', 'allow_extra_columns'},
        }
        if set(check) - common - supported[kind]:
            raise ValueError('Unsupported parameters in ' + kind + ' check')
        if 'description' in check:
            _text(check['description'], 'Check description')
        if 'scope' in check:
            check['scope'] = _text(check['scope'], 'scope')
        check['source'] = _relative(check.get('source'), 'source')
        if kind == 'data_contract':
            if Path(check['source']).suffix.lower() not in ('.csv','.json'):
                raise ValueError('Data contracts support CSV tables or JSON arrays of records')
            columns = check.get('columns')
            if not isinstance(columns, dict) or not columns: raise ValueError('Data contracts require a column schema')
            for name, schema in columns.items():
                _text(name, 'Column name')
                if not isinstance(schema, dict) or set(schema) - {'type', 'unit', 'nullable'}:
                    raise ValueError('Column schema supports type, unit and nullable')
                if schema.get('type') not in ('number', 'integer', 'string'): raise ValueError('Choose number, integer or string columns')
                if type(schema.get('nullable')) is not bool: raise ValueError('Declare nullable explicitly for every column')
                if schema['type'] in ('number', 'integer'): _text(schema.get('unit'), 'Numeric column unit (dimensionless if applicable)')
            check['identity_columns'] = _names(check.get('identity_columns'), 'identity_columns')
            if not set(check['identity_columns']) <= columns.keys(): raise ValueError('Identity columns must belong to the schema')
            if any(columns[name]['nullable'] for name in check['identity_columns']): raise ValueError('Sample identities cannot be nullable')
            check['units_file'] = _relative(check.get('units_file'), 'units_file')
            if type(check.get('allow_extra_columns', False)) is not bool: raise ValueError('allow_extra_columns must be boolean')
            split = check.get('split')
            if not isinstance(split, dict) or set(split) != {'column', 'identity_columns', 'expected_counts'}:
                raise ValueError('Declare split column, disjoint sample identity_columns and expected_counts')
            if split['column'] not in columns or columns[split['column']]['nullable']: raise ValueError('Split requires a nonnullable schema column')
            split['identity_columns'] = _names(split['identity_columns'], 'Split identity columns')
            if split['column'] in split['identity_columns']:
                raise ValueError('Split identity columns must not include the split column')
            if not set(split['identity_columns']) <= columns.keys() or any(columns[name]['nullable'] for name in split['identity_columns']):
                raise ValueError('Split identities must be nonnullable schema columns')
            counts = split['expected_counts']
            if not isinstance(counts, dict) or not counts or any(not isinstance(label, str) or not label or type(count) is not int or count < 1 for label, count in counts.items()):
                raise ValueError('Declare positive actual expected row counts for every split')
        if kind in {'numeric_compare', 'byte_compare'}:
            check['repeat'] = _relative(check.get('repeat'), 'repeat')
        if kind == 'numeric_compare':
            _tolerances(check)
            if 'pointers' in check:
                pointers = check['pointers']
                if not isinstance(pointers, list) or not pointers:
                    raise ValueError('Numeric comparison pointers must be a nonempty array')
                check['pointers'] = [_pointer(pointer) for pointer in pointers]
                if len(set(check['pointers'])) != len(check['pointers']):
                    raise ValueError('Numeric pointers must be unique')
        if kind in {'csv_integrity', 'csv_coverage'}:
            check['workspace'] = check.get('workspace', 'producer')
            if not isinstance(check['workspace'], str) or check['workspace'] not in {'producer', 'verifier'}:
                raise ValueError('CSV workspace must be producer or verifier')
            for name in ('required_columns', 'unique_by', 'numeric_columns'):
                check[name] = _names(check.get(name), name)
            if not set(check['unique_by'] + check['numeric_columns']) <= set(check['required_columns']):
                raise ValueError('Unit and numeric columns must belong to required_columns')
            expected = check.get('expected')
            if kind == 'csv_coverage' and not expected:
                raise ValueError('CSV coverage requires a nonempty expected matrix')
            if expected is not None:
                if not isinstance(expected, list) or not expected:
                    raise ValueError('Expected matrix must be a nonempty array of actual cells')
                identities = set()
                for cell in expected:
                    if not isinstance(cell, dict) or not set(check['unique_by']) <= set(cell) or not set(cell) <= set(check['required_columns']):
                        raise ValueError('Expected cells require all declared unit columns and only declared columns')
                    for name, value in cell.items():
                        if name in check['numeric_columns']:
                            if (isinstance(value, bool) or not isinstance(value, (int, float))
                                    or not _csv_expected(value, True).is_finite()):
                                raise ValueError('Expected ' + name + ' must be a finite number')
                        elif value is None or isinstance(value, (dict, list, bool)):
                            raise ValueError('Expected labels must be explicit scalar identities')
                        elif isinstance(value, (int, float)) and not math.isfinite(value):
                            raise ValueError('Expected labels must be finite')
                    identity = tuple(_csv_expected(cell[column], column in check['numeric_columns']) for column in check['unique_by'])
                    if identity in identities:
                        raise ValueError('Expected matrix contains duplicate statistical units')
                    identities.add(identity)
        if kind == 'paired_recompute':
            check['results'] = _relative(check.get('results'), 'results')
            for column in ('unit_column', 'baseline_column', 'candidate_column'):
                check[column] = _text(check.get(column), column)
            if len({check['unit_column'], check['baseline_column'], check['candidate_column']}) != 3:
                raise ValueError('Paired recomputation requires distinct identity and score columns')
            if not isinstance(check.get('direction'), str) or check['direction'] not in {'higher', 'lower'}:
                raise ValueError('Paired direction must be higher or lower')
            _tolerances(check)
            fields = check.get('fields')
            if not isinstance(fields, dict) or not PAIRED_FIELDS <= fields.keys():
                raise ValueError('Paired fields must bind both means, improvement and unit/observation counts')
            allowed = PAIRED_FIELDS | {'ci_low', 'ci_high', 'confidence'}
            if not set(fields) <= allowed:
                raise ValueError('Unsupported paired computed field')
            for name, pointer in fields.items():
                fields[name] = _pointer(pointer)
            if len(set(fields.values())) != len(fields):
                raise ValueError('Paired result fields require distinct numeric pointers')
            sampling = check.get('sampling')
            if sampling is None and ({'ci_low', 'ci_high', 'confidence'} & fields.keys()):
                raise ValueError('CI fields require explicit sampling options')
            if sampling is not None:
                if not isinstance(sampling, dict) or sampling.get('independent_units') is not True:
                    raise ValueError('Paired CI sampling requires independent_units:true')
                if set(sampling) - {'confidence', 'bootstrap_samples', 'seed', 'independent_units'}:
                    raise ValueError('Unsupported paired sampling options')
                sampling['confidence'] = _finite(sampling.get('confidence'), 'sampling.confidence')
                if not 0 < sampling['confidence'] < 1:
                    raise ValueError('Sampling confidence must be in (0,1)')
                for name, minimum in (('bootstrap_samples', 100), ('seed', 0)):
                    value = sampling.get(name)
                    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                        raise ValueError('Sampling ' + name + ' requires an explicit integer')
                if not {'ci_low', 'ci_high'} <= fields.keys():
                    raise ValueError('Explicit sampling must bind both CI endpoints')
    return result


class _Unavailable(ValueError):
    pass


class _DuplicateJSONKey(ValueError):
    """A JSON object repeats a key after JSON escape decoding."""

    def __init__(self, key):
        super().__init__(f'Duplicate JSON object key after decoding: {key!r}')


def _reject_duplicate_json_keys(pairs):
    """Build one JSON object while rejecting every repeated decoded key."""
    value = {}
    for key, item in pairs:
        if key in value:
            raise _DuplicateJSONKey(key)
        value[key] = item
    return value


def _file(workspace, relative):
    root = Path(workspace).resolve()
    if not root.is_dir():
        raise _Unavailable('Workspace is unavailable')
    path = root
    for component in PurePosixPath(relative).parts:
        path = path / component
        if path.is_symlink():
            raise _Unavailable('Symlink artifact references are not admissible')
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise _Unavailable('Artifact escapes its workspace')
    if not path.is_file():
        raise _Unavailable('Required actual file is missing or is not a regular file: ' + relative)
    return path


def _different(source, repeated):
    if source.resolve() == repeated.resolve() or os.path.samefile(source, repeated):
        raise _Unavailable('Repeat artifact aliases the producer file; distinct actual execution output is required')


def _resolve(value, pointer):
    if pointer == '':
        return value
    for part in pointer[1:].split('/'):
        part = part.replace('~1', '/').replace('~0', '~')
        if isinstance(value, list):
            if not part.isdigit() or (len(part) > 1 and part[0] == '0'):
                raise KeyError(pointer)
            value = value[int(part)]
        else:
            value = value[part]
    return value


def _safe_value(value):
    if isinstance(value, float) and not math.isfinite(value):
        return 'NaN' if math.isnan(value) else ('+Infinity' if value > 0 else '-Infinity')
    return value


def _leaf_numbers(value, pointer=''):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _leaf_numbers(item, pointer + '/' + str(key).replace('~', '~0').replace('/', '~1'))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _leaf_numbers(item, pointer + '/' + str(index))
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        yield pointer, value


def _status(statuses):
    return 'rejected' if 'rejected' in statuses else 'inconclusive' if 'inconclusive' in statuses else 'accepted'


def _compare_values(check, pointers, original, repeated):
    receipts = []
    for pointer in pointers:
        available = []
        values = []
        for value in (original, repeated):
            try:
                measurement = _resolve(value, pointer)
                present = isinstance(measurement, (int, float)) and not isinstance(measurement, bool)
            except (KeyError, IndexError, TypeError, ValueError):
                measurement, present = None, False
            available.append(present)
            values.append(measurement if present else None)
        finite = all(present and math.isfinite(value) for present, value in zip(available, values))
        nonfinite = any(present and not math.isfinite(value) for present, value in zip(available, values))
        matches = finite and numeric_isclose(*values, absolute_tolerance=check['absolute_tolerance'],
                                            relative_tolerance=check['relative_tolerance'])
        status = 'rejected' if nonfinite or finite and not matches else 'accepted' if matches else 'inconclusive'
        receipts.append({'pointer': pointer, 'original': _safe_value(values[0]), 'repeated': _safe_value(values[1]),
                         'present_in_both': all(available), 'finite_in_both': finite,
                         'absolute_difference': numeric_difference(*values) if finite else None,
                         'absolute_tolerance': check['absolute_tolerance'], 'relative_tolerance': check['relative_tolerance'],
                         'matches': matches, 'status': status})
    return receipts


def _numeric(check, producer, verifier):
    source, repeated = _file(producer, check['source']), _file(verifier, check['repeat'])
    _different(source, repeated)
    original = json.loads(source.read_text(), object_pairs_hook=_reject_duplicate_json_keys)
    repeat = json.loads(repeated.read_text(), object_pairs_hook=_reject_duplicate_json_keys)
    pointers = check.get('pointers')
    if pointers is None:
        pointers = sorted(set(dict(_leaf_numbers(original))) | set(dict(_leaf_numbers(repeat))))
    if not pointers:
        raise _Unavailable('Actual files contain no numeric measurements')
    receipts = _compare_values(check, pointers, original, repeat)
    # Reuse the established engine for finite complete artifacts. Scope-aware
    # receipts above also represent missing or nonfinite selected leaves safely.
    if all(entry['finite_in_both'] for entry in receipts) and all(math.isfinite(value) for _, value in list(_leaf_numbers(original)) + list(_leaf_numbers(repeat))):
        comparison = compare_result_files(source, repeated,
            absolute_tolerance=check['absolute_tolerance'], relative_tolerance=check['relative_tolerance'], pointers=pointers)
        if any(entry['matches'] != actual['matches'] for entry, actual in zip(receipts, comparison['comparisons'])):
            raise RuntimeError('Independent numerical check disagrees with existing comparison engine')
    return {'status': _status([entry['status'] for entry in receipts]), 'comparison_count': len(receipts),
            'comparisons': receipts, 'source': check['source'], 'repeat': check['repeat'],
            'verification_scope': 'Actual numeric artifact comparison; execution provenance and implementation independence are outside this check'}


def _bytes(check, producer, verifier):
    source, repeated = _file(producer, check['source']), _file(verifier, check['repeat'])
    _different(source, repeated)
    first_difference, offset, left_count, right_count = None, 0, 0, 0
    with source.open('rb') as left, repeated.open('rb') as right:
        while True:
            a, b = left.read(65536), right.read(65536)
            if not a and not b:
                break
            left_count += len(a)
            right_count += len(b)
            if first_difference is None and a != b:
                first_difference = offset + next((index for index, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
            offset += max(len(a), len(b))
    return {'status': 'inconclusive' if not left_count and not right_count else 'accepted' if first_difference is None else 'rejected',
            'source': check['source'], 'repeat': check['repeat'],
            'source_bytes': left_count, 'repeat_bytes': right_count,
            'first_difference_offset': first_difference, 'full_files_read': True,
            'verification_scope': 'Actual full-file byte equality; no content digest, artifact freeze or independent implementation claim'}


def _csv_expected(value, numeric):
    return Decimal(str(value)) if numeric else str(value)


def _csv_identity(columns, identity):
    return dict(zip(columns, map(str, identity)))


def _read_csv(path):
    with path.open(newline='') as stream:
        reader = csv.DictReader(stream, strict=True)
        columns = reader.fieldnames
        if not columns:
            raise _Unavailable('CSV has no readable header')
        return columns, list(reader)


def _csv(check, producer, verifier):
    path = _file(producer if check['workspace'] == 'producer' else verifier, check['source'])
    columns, rows = _read_csv(path)
    issues = []
    if len(columns) != len(set(columns)):
        issues.append({'check': 'unique_header', 'problem': 'Duplicate CSV column names'})
    missing_columns = sorted(set(check['required_columns']) - set(columns))
    if missing_columns:
        issues.append({'check': 'required_columns', 'missing': missing_columns})
    if not rows:
        issues.append({'check': 'observed_units', 'problem': 'No observed rows'})
    identities, normalized = defaultdict(list), []
    for index, row in enumerate(rows):
        parsed = {}
        if None in row or any(value is None for value in row.values()):
            issues.append({'check': 'row_shape', 'row': index, 'problem': 'CSV row width differs from header'})
        for column in check['required_columns']:
            value = row.get(column)
            if value is None or value == '' or (column in check['unique_by'] and not value.strip()):
                issues.append({'check': 'nonempty_required_value', 'row': index, 'column': column})
                continue
            if column in check['numeric_columns']:
                try:
                    value = Decimal(value)
                except InvalidOperation:
                    issues.append({'check': 'numeric_column', 'row': index, 'column': column, 'actual': str(value)})
                    continue
                if not value.is_finite():
                    issues.append({'check': 'finite_numeric', 'row': index, 'column': column, 'actual': str(value)})
                    continue
                parsed[column] = value
            else:
                parsed[column] = value
        identity = tuple(parsed.get(column) for column in check['unique_by'])
        if None not in identity:
            identities[identity].append(index)
        normalized.append(parsed)
    duplicates = [{'identity': _csv_identity(check['unique_by'], identity), 'rows': indices}
                  for identity, indices in identities.items() if len(indices) > 1]
    if duplicates:
        issues.append({'check': 'unique_statistical_unit', 'duplicates': duplicates})
    missing, unexpected, incompatible = [], [], []
    if check.get('expected') is not None:
        expected = {tuple(_csv_expected(cell[column], column in check['numeric_columns']) for column in check['unique_by']): cell
                    for cell in check['expected']}
        missing = [deepcopy(cell) for identity, cell in expected.items() if identity not in identities]
        unexpected = [_csv_identity(check['unique_by'], identity) for identity in identities if identity not in expected]
        for identity, cell in expected.items():
            for index in identities.get(identity, []):
                for column, value in cell.items():
                    wanted = _csv_expected(value, column in check['numeric_columns'])
                    if normalized[index].get(column) != wanted:
                        incompatible.append({'row': index, 'identity': _csv_identity(check['unique_by'], identity),
                                             'column': column, 'expected': value, 'actual': rows[index].get(column)})
        if missing or unexpected or incompatible:
            issues.append({'check': 'expected_matrix', 'missing': missing, 'unexpected': unexpected, 'incompatible': incompatible})
    return {'status': 'rejected' if issues else 'accepted', 'source': check['source'], 'workspace': check['workspace'],
            'columns': columns, 'required_columns': check['required_columns'], 'unique_by': check['unique_by'],
            'numeric_columns': check['numeric_columns'], 'row_count': len(rows), 'unique_units': len(identities),
            'expected_cells': len(check.get('expected') or []), 'missing': missing, 'unexpected': unexpected,
            'incompatible': incompatible, 'issues': issues,
            'verification_scope': 'All actual CSV rows checked for declared columns, finite values, unit identity and configured matrix; row count is not a training-replication count'}


def _data_contract(check, producer, verifier):
    """Check schema, literal units and sample partitioning of actual CSV/JSON."""
    path = _file(producer, check['source'])
    is_csv = path.suffix.lower() != '.json'
    if not is_csv:
        records = json.loads(path.read_text(), object_pairs_hook=_reject_duplicate_json_keys)
        if not isinstance(records, list): raise ValueError('Raw JSON data must be an array of records')
        columns = sorted({name for row in records if isinstance(row,dict) for name in row})
        handle = None; rows = iter(records)
    else:
        handle = path.open(newline='',encoding='utf-8-sig')
        reader = csv.DictReader(handle, strict=True); columns = reader.fieldnames or []; rows = iter(reader)
    schemas = check['columns']; issues = []; issue_count = 0
    def issue(value):
        nonlocal issue_count
        issue_count += 1
        if len(issues) < 200: issues.append(value)
    if len(columns) != len(set(columns)): issue({'check': 'unique_header'})
    missing = sorted(set(schemas)-set(columns))
    extra = sorted(set(columns)-set(schemas)) if not check.get('allow_extra_columns', False) else []
    if missing or extra: issue({'check': 'schema_columns', 'missing': missing, 'extra': extra})
    text_identities = {name for name in check['identity_columns'] + check['split']['identity_columns'] if schemas[name]['type'] == 'string'}
    identities = set(); partitions = {}; counts = defaultdict(int); nullable_counts = defaultdict(int); row_count = 0
    try:
        units = json.loads(_file(producer, check['units_file']).read_text(), object_pairs_hook=_reject_duplicate_json_keys)
        expected_units = {name: schema['unit'] for name, schema in schemas.items() if schema['type'] != 'string'}
        if not isinstance(units, dict) or not isinstance(units.get('units'), dict) or any(units['units'].get(name) != unit for name, unit in expected_units.items()):
            issue({'check': 'declared_units', 'expected': expected_units, 'actual': units.get('units') if isinstance(units, dict) else None})
        for index, row in enumerate(rows):
            row_count += 1
            if not isinstance(row,dict): issue({'check':'row_shape','row':index}); continue
            if None in row or any(name not in row for name in schemas) or (is_csv and any(value is None for value in row.values())):
                issue({'check': 'row_shape', 'row': index})
            normalized = {}
            for name, schema in schemas.items():
                value = row.get(name)
                blank_identity = name in text_identities and isinstance(value,str) and not value.strip()
                if value is None or value == '' or blank_identity:
                    nullable_counts[name] += 1; normalized[name] = None
                    if not schema['nullable']: issue({'check': 'missing_value', 'row': index, 'column': name})
                    continue
                try:
                    if schema['type'] == 'string':
                        if not isinstance(value,str): raise ValueError()
                        normalized[name] = value
                    else:
                        if isinstance(value,bool) or not isinstance(value,(str,int,float)): raise ValueError()
                        if path.suffix.lower() == '.json' and isinstance(value,str): raise ValueError()
                        number = Decimal(str(value))
                        if not number.is_finite(): raise ValueError()
                        if schema['type'] == 'integer':
                            if number != number.to_integral_value(): raise ValueError()
                            normalized[name] = int(number)
                        else:
                            number = float(number)
                            if not math.isfinite(number): raise ValueError()
                            normalized[name] = number
                except (TypeError,ValueError,InvalidOperation,OverflowError):
                    normalized[name] = None
                    issue({'check': 'column_type', 'row': index, 'column': name, 'expected': schema['type']})
            identity = tuple(normalized.get(name) for name in check['identity_columns'])
            if identity in identities: issue({'check': 'duplicate_sample_identity', 'row': index})
            identities.add(identity)
            split = check['split']; partition = normalized.get(split['column']); counts[partition] += 1
            sample = tuple(normalized.get(name) for name in split['identity_columns'])
            previous = partitions.setdefault(sample, partition)
            if previous != partition: issue({'check': 'split_leakage', 'row': index, 'partitions': [previous, partition]})
        if row_count == 0: issue({'check': 'observed_rows', 'problem': 'No observed samples'})
        if dict(counts) != check['split']['expected_counts']:
            issue({'check': 'split_counts', 'expected': check['split']['expected_counts'], 'actual': dict(counts)})
    finally:
        if handle is not None: handle.close()
    return {'status': 'rejected' if issue_count else 'accepted', 'source': check['source'], 'units_file': check['units_file'],
        'columns': schemas, 'identity_columns': check['identity_columns'], 'split': check['split'],
        'row_count': row_count, 'nullable_counts': dict(nullable_counts), 'issues': issues,
        'issue_count': issue_count, 'issues_truncated': issue_count > len(issues),
        'verification_scope': 'Literal declared schema and unit labels, missing-value policy, sample identity and split disjointness; physical unit correctness and study validity require scientific review'}


def _paired(check, producer, verifier):
    source, results_file = _file(producer, check['source']), _file(producer, check['results'])
    columns, rows = _read_csv(source)
    required = {check['unit_column'], check['baseline_column'], check['candidate_column']}
    if not required <= set(columns):
        return {'status': 'rejected', 'issues': [{'check': 'paired_columns', 'missing': sorted(required - set(columns))}],
                'verification_scope': 'Arithmetic reanalysis of actual paired observations'}
    if len(columns) != len(set(columns)):
        return {'status': 'rejected', 'issues': [{'check': 'paired_columns', 'problem': 'Duplicate CSV headers'}],
                'verification_scope': 'Arithmetic reanalysis of actual paired observations'}
    grouped, issues = defaultdict(list), []
    for index, row in enumerate(rows):
        if None in row or any(value is None for value in row.values()):
            issues.append({'row': index, 'problem': 'Paired CSV row width differs from its header'})
        identity = row.get(check['unit_column'])
        if not identity or not identity.strip():
            issues.append({'row': index, 'problem': 'Missing statistical unit identity'})
            continue
        values = []
        for column in (check['baseline_column'], check['candidate_column']):
            try:
                values.append(paired_score(row[column]))
            except (KeyError, TypeError, ValueError):
                issues.append({'row': index, 'column': column, 'problem': 'Missing or nonfinite actual paired score'})
        if len(values) == 2:
            grouped[identity].append(values)
    if issues or not grouped:
        return {'status': 'rejected', 'issues': issues or [{'problem': 'No actual paired observations'}],
                'verification_scope': 'Arithmetic reanalysis of actual paired observations'}
    means, differences = paired_unit_statistics(grouped, check['direction'])
    measured = {'baseline_mean': float(means[:, 0].mean()), 'candidate_mean': float(means[:, 1].mean()),
                'improvement': float(differences.mean()),
                'unit_count': len(grouped), 'observation_count': sum(len(values) for values in grouped.values())}
    if check.get('sampling'):
        sampling = check['sampling']
        computed = paired_csv(source, unit_column=check['unit_column'], baseline_column=check['baseline_column'],
            candidate_column=check['candidate_column'], direction=check['direction'],
            confidence=sampling['confidence'], bootstrap_samples=sampling['bootstrap_samples'], seed=sampling['seed'])
        measured.update({key: computed[key] for key in ('ci_low', 'ci_high', 'confidence')})
    try:
        expected = json.loads(results_file.read_text(), object_pairs_hook=_reject_duplicate_json_keys)
    except _DuplicateJSONKey as exc:
        return {'status': 'rejected', 'source': check['source'], 'results': check['results'],
                'reason': str(exc),
                'verification_scope': 'Paired recomputation result objects must not contain duplicate keys after JSON escape decoding'}
    receipts = []
    for field, pointer in check['fields'].items():
        is_count = field in ('unit_count', 'observation_count')
        try:
            value = _resolve(expected, pointer)
            present = isinstance(value, (int, float)) and (is_count or not isinstance(value, bool))
        except (KeyError, IndexError, TypeError, ValueError):
            value, present = None, False
        absolute_tolerance = 0 if is_count else check['absolute_tolerance']
        relative_tolerance = 0 if is_count else check['relative_tolerance']
        if is_count:
            # Recomputed counts are nonnegative integers. Exact equality also
            # rejects fractional and nonfinite values without float conversion.
            matches = present and not isinstance(value, bool) and value == measured[field]
        else:
            finite = present and math.isfinite(value)
            matches = finite and numeric_isclose(measured[field], value,
                absolute_tolerance=absolute_tolerance, relative_tolerance=relative_tolerance)
        status = 'accepted' if matches else 'rejected' if present else 'inconclusive'
        receipts.append({'field': field, 'pointer': pointer, 'original': _safe_value(value) if present else None,
                         'recomputed': measured[field], 'present': present, 'matches': matches, 'status': status,
                         'absolute_tolerance': absolute_tolerance, 'relative_tolerance': relative_tolerance})
    return {'status': _status([entry['status'] for entry in receipts]), 'source': check['source'], 'results': check['results'],
            'measured': measured, 'comparisons': receipts,
            'sampling': deepcopy(check.get('sampling')), 'unit_column': check['unit_column'],
            'verification_scope': 'Arithmetic reanalysis from actual observations with equal unit-cluster weights; no experiment rerun or independent implementation certification',
            'assumptions': ['Statistical units are appropriate for the intended estimand',
                            'CSV baseline and candidate columns refer to the same paired observations'] +
                           (['Declared unit clusters are independently sampled; CI conditions on observed fitted models'] if check.get('sampling') else [])}


def check_contract(contract, producer_workspace: Path, verifier_workspace: Path):
    """Read current artifacts, return machine scope, and never write or execute.

    Contradictory finite values, nonfinite measurements or violated CSV integrity
    reject the handoff. Missing/unreadable files or missing numeric evidence are
    inconclusive. A definite rejection takes priority over unavailable evidence.
    Caller must separately verify run provenance and current node revisions.
    """
    normalized = validate_contract(contract)
    checks = []
    functions = {'numeric_compare': _numeric, 'byte_compare': _bytes,
                 'csv_integrity': _csv, 'csv_coverage': _csv, 'paired_recompute': _paired, 'data_contract': _data_contract}
    for configured in normalized['checks']:
        try:
            result = functions[configured['kind']](configured, producer_workspace, verifier_workspace)
        except (_Unavailable, OSError, UnicodeError, json.JSONDecodeError, csv.Error) as exc:
            result = {'status': 'inconclusive', 'reason': str(exc),
                      'verification_scope': 'Requested actual-file check could not be completed'}
        except _DuplicateJSONKey as exc:
            result = {'status': 'rejected', 'reason': str(exc),
                      'verification_scope': f'Actual JSON artifacts for the {configured["kind"]} check must not contain duplicate keys after JSON escape decoding'}
        except ValueError as exc:
            # A computation that cannot establish the selected arithmetic scope
            # is unavailable; finite contradictory receipts are handled above.
            result = {'status': 'inconclusive', 'reason': str(exc),
                      'verification_scope': 'Requested arithmetic check could not be completed'}
        checks.append({'id': configured['id'], 'kind': configured['kind'],
                       'scope': configured.get('scope'), **result})
    assumptions = ['Worker binds the actual producer and verifier runs to the current editable contract and node revisions',
                   'Numerical or byte agreement does not establish an independent implementation or scientific truth']
    for result in checks:
        assumptions.extend(result.get('assumptions', []))
    return {'verification_status': _status([result['status'] for result in checks]),
            'producer_node_id': normalized['producer_node_id'], 'checks': checks,
            'verification_scope': 'Only configured checks on current actual files and explicitly selected arithmetic; execution, independence and scientific interpretation require separate evidence',
            'assumptions': list(dict.fromkeys(assumptions))}
