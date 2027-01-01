"""Host writes reject invalid shapes without changing persisted host settings (#326)."""
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
INVALID_FIELDS = {
    'name': [None, 5, False, [], {}],
    'kind': [None, 5, False, [], {}],
    'config': [None, 5, False, [], 'not an object'],
}


def assert_invalid(response, field):
    assert response.status_code == 422, response.text[:1000]
    detail = response.json()['detail']
    assert detail['code'] == 'INVALID_HOST_FIELD'
    assert field in detail['message']
    assert detail['retryable'] is False


def case_create(client):
    before = client.get('/api/hosts').json()
    assert_invalid(client.post('/api/hosts', json={}), 'name')
    for field, values in INVALID_FIELDS.items():
        for value in values:
            assert_invalid(client.post('/api/hosts', json={'name': 'Host', field: value}), field)
    assert client.get('/api/hosts').json() == before


def case_edit(client):
    created = client.post('/api/hosts', json={'name': 'Host', 'config': {'custom': 1}})
    assert created.status_code == 200, created.text
    ident = created.json()['id']
    path = '/api/hosts/' + ident
    # A failed edit must not reset a known connection status.
    assert client.post(path + '/test').status_code == 200
    before = client.get('/api/hosts').json()
    for field, values in INVALID_FIELDS.items():
        for value in values:
            assert_invalid(client.patch(path, json={'name': 'Other', field: value}), field)
    assert client.get('/api/hosts').json() == before


def case_valid(client):
    response = client.post('/api/hosts', json={'name': 'Host'})
    assert response.status_code == 200, response.text
    host = response.json()
    assert host['kind'] == 'local' and host['config'] == {}
    config = {'workspace': '/example', 'custom': {'nested': [1]}}
    update = client.patch('/api/hosts/' + host['id'], json={'config': config})
    assert update.status_code == 200, update.text
    updated = update.json()
    assert updated['config'] == config
    assert updated['name'] == 'Host' and updated['kind'] == 'local'
    assert updated['status'] == 'untested'


@pytest.mark.parametrize('case', ['create', 'edit', 'valid'])
def test_host_write_validation(tmp_path, case):
    env = {**os.environ, 'FOREST_DATA_DIR': str(tmp_path / 'data'),
           'FOREST_DATABASE_URL': 'sqlite:///' + str(tmp_path / 'hosts.sqlite'),
           'FOREST_OWNER_TOKEN': uuid4().hex, 'FOREST_MODEL': '', 'PYTHONPATH': str(ROOT)}
    result = subprocess.run([sys.executable, __file__, case], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


if __name__ == '__main__':
    from fastapi.testclient import TestClient
    from services.api.main import app
    with TestClient(app, raise_server_exceptions=False) as client:
        globals()['case_' + sys.argv[1]](client)
