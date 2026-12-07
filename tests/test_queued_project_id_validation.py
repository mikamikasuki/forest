"""Queued research routes reject an invalid project_id before any DB access (issue #326)."""
from __future__ import annotations
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
from uuid import uuid4

import pytest

from test_api import add_node, create, ok

ROOT = Path(__file__).resolve().parents[1]

ROUTES = (
    ('ideas', '/api/research/ideas', {'topic': 'sentinel topic'}),
    ('suggest_paths', '/api/research/suggest-paths', {'scope': 'project'}),
    ('review', '/api/reviews', {'target': 'sentinel review target'}),
    ('analysis', '/api/analysis/run', {'analysis_type': 'descriptive'}),
)

INVALID_PROJECT_IDS = {
    'missing': object(),
    'null': None,
    'boolean': True,
    'numeric': 7,
    'float': 1.5,
    'empty': '',
    'whitespace': '   ',
    'list': ['project-id'],
    'object': {'id': 'project-id'},
}


def _assert_project_id_error(response, path, label):
    assert response.status_code == 422, (path, label, response.text[:2000])
    detail = response.json()['detail']
    assert detail['code'] == 'INVALID_PROJECT_ID', (path, label, detail)
    assert 'project_id' in detail['message'], (path, label, detail)
    assert detail['retryable'] is False, (path, label, detail)


def case_invalid_project_id_rejected_before_db(client):
    import services.api.resources as resources

    class ExplodingSession:
        @classmethod
        def begin(cls):
            raise AssertionError('database access happened before project_id validation')

        def __call__(self, *args, **kwargs):
            raise AssertionError('database access happened before project_id validation')

    with patch.object(resources, 'Session', ExplodingSession):
        for _kind, path, extra in ROUTES:
            for label, value in INVALID_PROJECT_IDS.items():
                body = dict(extra)
                if label != 'missing':
                    body['project_id'] = value
                _assert_project_id_error(client.post(path, json=body), path, label)


def case_nonexistent_project_id_still_returns_not_found(client):
    missing_id = uuid4().hex
    for _kind, path, extra in ROUTES:
        body = {'project_id': missing_id, **extra}
        response = client.post(path, json=body)
        assert response.status_code == 404, (path, response.text[:2000])
        assert response.json()['detail']['code'] == 'NOT_FOUND', (path, response.text[:2000])


def case_valid_project_id_preserves_behavior(client):
    sentinel = uuid4().hex
    for kind, path, extra in ROUTES:
        project = create(client)
        body = {'project_id': project['id'], 'request_id': uuid4().hex,
                'sentinel': sentinel, **extra}
        run = ok(client.post(path, json=body))
        assert run['kind'] == kind, (path, run)
        assert run['status'] == 'queued', (path, run)
        assert run['config']['sentinel'] == sentinel, (path, run['config'])

    for scope in ('node', 'branch'):
        project = create(client)
        node = add_node(client, project)
        marker = uuid4().hex
        run = ok(client.post('/api/research/suggest-paths', json={
            'project_id': project['id'], 'scope': scope, 'node_id': node['id'],
            'request_id': uuid4().hex, 'sentinel': marker}))
        assert run['kind'] == 'suggest_paths', run
        assert run['config']['scope'] == scope, run['config']
        assert run['config']['sentinel'] == marker, run['config']

    invalid_scope = client.post('/api/research/suggest-paths', json={
        'project_id': project['id'], 'scope': 'bogus', 'node_id': node['id']})
    assert invalid_scope.status_code == 422, invalid_scope.text[:2000]
    assert invalid_scope.json()['detail']['code'] == 'INVALID_SCOPE', invalid_scope.text[:2000]


def _insert_run(project_id, status):
    from services.api.db import Session, TaskRun

    with Session.begin() as session:
        run = TaskRun(project_id=project_id, request_id=uuid4().hex,
                      kind='experiment', status=status)
        session.add(run)
        session.flush()
        run_id = run.id
    return run_id


def case_completed_run_in_same_project_is_accepted(client):
    project = create(client)
    run_id = _insert_run(project['id'], 'completed')
    run = ok(client.post('/api/analysis/run', json={
        'project_id': project['id'], 'analysis_type': 'descriptive',
        'run_ids': [run_id], 'request_id': uuid4().hex}))
    assert run['kind'] == 'analysis', run
    assert run['status'] == 'queued', run
    assert run['config']['run_ids'] == [run_id], run['config']


def case_completed_run_from_another_project_returns_cross_project(client):
    project = create(client)
    other = create(client)
    run_id = _insert_run(other['id'], 'completed')
    response = client.post('/api/analysis/run', json={
        'project_id': project['id'], 'analysis_type': 'descriptive',
        'run_ids': [run_id], 'request_id': uuid4().hex})
    assert response.status_code == 422, response.text[:2000]
    detail = response.json()['detail']
    assert detail['code'] == 'CROSS_PROJECT', detail


def case_noncompleted_run_in_same_project_returns_ineligible(client):
    project = create(client)
    run_id = _insert_run(project['id'], 'running')
    response = client.post('/api/analysis/run', json={
        'project_id': project['id'], 'analysis_type': 'descriptive',
        'run_ids': [run_id], 'request_id': uuid4().hex})
    assert response.status_code == 422, response.text[:2000]
    detail = response.json()['detail']
    assert detail['code'] == 'INELIGIBLE_RUNS', detail


CASES = [name.removeprefix('case_') for name in list(globals()) if name.startswith('case_')]


@pytest.mark.parametrize('case', CASES)
def test_isolated_queued_project_id_validation(tmp_path, case):
    env = {**os.environ, 'FOREST_DATA_DIR': str(tmp_path / 'data'),
           'FOREST_DATABASE_URL': 'sqlite:///' + str(tmp_path / 'project-id.sqlite'),
           'FOREST_OWNER_TOKEN': uuid4().hex, 'FOREST_MODEL': '', 'PYTHONPATH': str(ROOT)}
    result = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--case', case],
                            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


if __name__ == '__main__':
    from fastapi.testclient import TestClient
    from services.api.main import app
    selected = sys.argv[2]
    assert selected in CASES
    with TestClient(app) as client:
        globals()['case_' + selected](client)
