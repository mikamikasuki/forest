"""Strict decoding of scientific metrics artifacts before result promotion."""
from __future__ import annotations

import json
import re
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


def pointer_array_index(token: str) -> int:
    """Only 0 or a nonzero ASCII digit followed by digits is a JSON Pointer array index."""
    if not re.fullmatch(r'0|[1-9][0-9]*', token):
        raise ValueError('Invalid JSON Pointer array index')
    return int(token)
