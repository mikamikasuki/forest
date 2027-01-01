"""Strict decoding of scientific artifacts before evidence collection and result promotion."""
from __future__ import annotations

import json
import re
from pathlib import Path


def load_artifact_json(path, *, description):
    """Decode JSON without silently discarding repeated fields in any object."""
    def unique_keys(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError(f'Duplicate JSON key {key!r} makes {description} ambiguous')
            value[key] = item
        return value

    return json.loads(Path(path).read_text(), object_pairs_hook=unique_keys)


def load_metrics_json(path):
    """Parse a metrics file, refusing repeated keys instead of keeping the last value."""
    return load_artifact_json(path, description='the metrics file')


def pointer_array_index(token: str) -> int:
    """Only 0 or a nonzero ASCII digit followed by digits is a JSON Pointer array index."""
    if not re.fullmatch(r'0|[1-9][0-9]*', token):
        raise ValueError('Invalid JSON Pointer array index')
    return int(token)
