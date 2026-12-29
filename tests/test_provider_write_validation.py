"""Invalid provider writes must not corrupt persisted configuration (#326)."""
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
VALID = {'name': 'Local provider', 'base_url': 'http://127.0.0.1:1/v1', 'model': 'test'}
INVALID = {
    'name': [None, 5, False, [], {}],
    'model': [None, 5, False, [], {}],
    'kind': [None, 5, False, [], {}, 'unknown'],
    'base_url': [None, 5, False, [], {}, '', 'ftp://example.test', 'http://', 'http://[broken'],
    'allow_paid': [None, 0, 1, 'false', [], {}],
    'config': [None, 5, False, [], 'not an object'],
    'api_key': [5, False, [], {}],
}


def assert_invalid(response, field):
    assert response.status_code == 422, response.text[:1000]
    detail = response.json()['detail']
    assert detail['code'] == 'INVALID_PROVIDER_FIELD'
    assert field in detail['message']
    assert detail['retryable'] is False


def case_create(client):
    before = client.get('/api/providers').json()
    for field in ('name', 'base_url', 'model'):
        assert_invalid(client.post('/api/providers', json={k: v for k, v in VALID.items() if k != field}), field)
    for field, values in INVALID.items():
        for value in values:
            assert_invalid(client.post('/api/providers', json={**VALID, field: value}), field)
    assert_invalid(client.post('/api/providers', json={**VALID, 'kind': 'codex_cli', 'base_url': 'https://example.test'}), 'base_url')
    assert client.get('/api/providers').json() == before


def case_edit(client):
    response = client.post('/api/providers', json=VALID)
    assert response.status_code == 200, response.text
    path = '/api/providers/' + response.json()['id']
    before = client.get('/api/providers').json()
    for field, values in INVALID.items():
        for value in values:
            assert_invalid(client.patch(path, json={'name': 'Changed', field: value}), field)
    assert_invalid(client.patch(path, json={'kind': 'codex_cli', 'base_url': 'https://example.test'}), 'base_url')
    assert client.get('/api/providers').json() == before


def case_valid(client):
    response = client.post('/api/providers', json={**VALID, 'kind': 'openai', 'api_key': None})
    assert response.status_code == 200, response.text
    item = response.json()
    assert item['allow_paid'] is False and item['config'] == {}
    path = '/api/providers/' + item['id']
    update = client.patch(path, json={'kind': 'codex_cli', 'model': 'new-model', 'config': {'custom': 1}})
    assert update.status_code == 200, update.text
    updated = update.json()
    assert updated['kind'] == 'codex_cli' and updated['model'] == 'new-model'
    assert updated['base_url'] == VALID['base_url'] and updated['name'] == VALID['name']
    assert updated['config'] == {'custom': 1} and updated['allow_paid'] is False
    before = client.get('/api/providers').json()
    assert_invalid(client.patch(path, json={'base_url': 'https://example.test'}), 'base_url')
    assert client.get('/api/providers').json() == before


@pytest.mark.parametrize('case', ['create', 'edit', 'valid'])
def test_provider_write_validation(tmp_path, case):
    env = {**os.environ, 'FOREST_DATA_DIR': str(tmp_path / 'data'),
           'FOREST_DATABASE_URL': 'sqlite:///' + str(tmp_path / 'providers.sqlite'),
           'FOREST_OWNER_TOKEN': uuid4().hex, 'FOREST_MODEL': '', 'PYTHONPATH': str(ROOT)}
    result = subprocess.run([sys.executable, __file__, case], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


if __name__ == '__main__':
    from fastapi.testclient import TestClient
    from services.api.main import app
    with TestClient(app, raise_server_exceptions=False) as client:
        globals()['case_' + sys.argv[1]](client)
