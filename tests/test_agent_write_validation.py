"""Invalid agent write shapes must return actionable 422 errors (#326)."""
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
VALID = {'name': 'Custom reviewer', 'role': 'Reviewer'}
INVALID = {
    'name': [None, 5, False, [], {}],
    'role': [None, 5, False, [], {}],
    'instructions': [None, 5, False, [], {}],
    'enabled': [None, 0, 1, 'false', [], {}],
    'provider_id': [False, 5, [], {}],
}


def assert_invalid(response, field):
    assert response.status_code == 422, response.text[:1000]
    detail = response.json()['detail']
    assert detail['code'] == 'INVALID_AGENT_FIELD'
    assert field in detail['message']
    assert detail['retryable'] is False


def case_create(client):
    before = client.get('/api/agents').json()
    assert_invalid(client.post('/api/agents', json={'role': 'Reviewer'}), 'name')
    assert_invalid(client.post('/api/agents', json={'name': 'Reviewer'}), 'role')
    for field, values in INVALID.items():
        for value in values:
            assert_invalid(client.post('/api/agents', json={**VALID, field: value}), field)
    assert client.get('/api/agents').json() == before


def case_edit(client):
    response = client.post('/api/agents', json=VALID)
    assert response.status_code == 200, response.text
    path = '/api/agents/' + response.json()['id']
    before = client.get('/api/agents').json()
    for field, values in INVALID.items():
        for value in values:
            assert_invalid(client.patch(path, json={'name': 'Changed', field: value}), field)
    assert client.get('/api/agents').json() == before


def case_valid(client):
    response = client.post('/api/agents', json={**VALID, 'provider_id': None, 'tools': ['finish']})
    assert response.status_code == 200, response.text
    item = response.json()
    assert item['enabled'] is True and item['instructions'] == ''
    assert item['config']['tools_customized'] is True
    path = '/api/agents/' + item['id']
    update = client.patch(path, json={'enabled': False, 'instructions': 'Review actual evidence', 'provider_id': None})
    assert update.status_code == 200, update.text
    updated = update.json()
    assert updated['enabled'] is False and updated['instructions'] == 'Review actual evidence'
    assert updated['name'] == item['name'] and updated['tools'] == ['finish']
    assert updated['config']['tools_customized'] is True
    bad_policy = client.patch(path, json={'tools': ['not-a-tool']})
    assert bad_policy.status_code == 422
    assert bad_policy.json()['detail']['code'] == 'INVALID_TOOL_POLICY'


@pytest.mark.parametrize('case', ['create', 'edit', 'valid'])
def test_agent_write_validation(tmp_path, case):
    env = {**os.environ, 'FOREST_DATA_DIR': str(tmp_path / 'data'),
           'FOREST_DATABASE_URL': 'sqlite:///' + str(tmp_path / 'agents.sqlite'),
           'FOREST_OWNER_TOKEN': uuid4().hex, 'FOREST_MODEL': '', 'PYTHONPATH': str(ROOT)}
    result = subprocess.run([sys.executable, __file__, case], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


if __name__ == '__main__':
    from fastapi.testclient import TestClient
    from services.api.main import app
    with TestClient(app, raise_server_exceptions=False) as client:
        globals()['case_' + sys.argv[1]](client)
