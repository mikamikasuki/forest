"""Remap structured submission references when a project is copied or imported."""
from __future__ import annotations

import json

from .profile import publication_profile


def publication_artifact_kind(relative, config):
    """Return the recognized structured artifact kind for a project-relative path."""
    path = str(relative).replace('\\', '/')
    if path == 'submission_review.json' or path.endswith('/workspace/submission_review.json'):
        return 'submission_review'
    try:
        profile = publication_profile(config or {})
    except (TypeError, ValueError):
        return None
    manifest = profile.get('evidence_manifest')
    if isinstance(manifest, str):
        manifest = manifest.replace('\\', '/').lstrip('/')
        if path == manifest or path.endswith('/workspace/' + manifest):
            return 'submission_evidence'
    return None


def remap_publication_artifact(relative, data, config, remap):
    """Return remapped JSON bytes for a service-owned publication artifact.

    Only the configured evidence manifest and submission review files are
    parsed. Other project files, and invalid JSON, are returned as None so the
    caller preserves their exact bytes.
    """
    if publication_artifact_kind(relative, config) is None:
        return None
    try:
        value = json.loads(bytes(data).decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    mapped = remap(value)
    if mapped == value:
        return None
    return (json.dumps(mapped, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
