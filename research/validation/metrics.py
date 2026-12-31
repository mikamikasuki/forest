"""Strict decoding of scientific metrics artifacts before result promotion."""
from __future__ import annotations

import json
from pathlib import Path


def _unique_keys(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f'Duplicate JSON key {key!r} makes the metrics file ambiguous')
        value[key] = item
    return value


def load_metrics_json(path):
    """Parse a metrics file, refusing repeated keys instead of keeping the last value."""
    return json.loads(Path(path).read_text(), object_pairs_hook=_unique_keys)


COMMAND_RESULT_METADATA = frozenset({
    'command_exit_code', 'elapsed', 'repository_source',
    'container_execution', 'remote_execution',
})


def metric_pointer(metric):
    """Map an objective metric path to the JSON pointer used by numeric checks."""
    if not isinstance(metric, str):
        return None
    text = metric.strip()
    if not text:
        return None
    parts = text.strip('/').replace('/', '.').split('.')
    if any(not part for part in parts):
        return None
    return '/' + '/'.join(part.replace('~', '~0').replace('/', '~1') for part in parts)


def recorded_metric_numbers(stored_value, current_numbers, *, strip_command_metadata=False):
    """Read numeric leaves recorded at execution, excluding runner envelope fields."""
    from research.paper.evidence import _numbers
    if strip_command_metadata and isinstance(stored_value, dict):
        stored_value = {
            key: value for key, value in stored_value.items()
            if key not in COMMAND_RESULT_METADATA or metric_pointer(key) in current_numbers
        }
    return dict(_numbers(stored_value))


def numerical_coverage_pointers(numbers, recorded_numbers, checked_pointers, *, objective_metric=None):
    """Require exact two-way coverage of recorded, current and objective leaves."""
    required = set(numbers) | set(recorded_numbers)
    objective = metric_pointer(objective_metric)
    if objective:
        required.add(objective)
    missing = sorted(required - set(checked_pointers))
    mismatches = []
    if recorded_numbers:
        for pointer in sorted(required):
            if pointer not in numbers or pointer not in recorded_numbers:
                mismatches.append(pointer)
            elif isinstance(recorded_numbers[pointer], bool) or numbers[pointer] != recorded_numbers[pointer]:
                mismatches.append(pointer)
    return missing, mismatches
