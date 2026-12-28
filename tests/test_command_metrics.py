"""Command adapters must not promote ambiguous metric artifacts."""
import json
from pathlib import Path

import pytest

from runners.container import execute_container
from runners.remote import execute_remote


@pytest.mark.parametrize('backend', ['container', 'remote'])
@pytest.mark.parametrize('require_metrics', [False, True])
@pytest.mark.parametrize('payload,invalid', [
    ('{"score":1,"score":99}', True),
    ('{"score":1,"sc\\u006fre":1}', True),
    ('{"score":42,"nested":[{"a":1,"a":2}]}', True),
    ('{"score":42,"nested":[{"a":1},{"a":2}]}', False),
])
def test_command_adapter_metrics_duplicate_keys(tmp_path, monkeypatch, backend, require_metrics, payload, invalid):
    # Only the external transport/engine is stubbed. The adapter's actual local
    # artifact ingestion, execution receipt and result propagation run normally.
    workspace, output = tmp_path / 'workspace', tmp_path / 'output'
    workspace.mkdir()
    output.mkdir()
    artifact = 'measurements.json'
    monkeypatch.delenv('FOREST_RUN_ID', raising=False)

    class CompletedRunner:
        def __init__(self, config):
            pass

        def status(self, job):
            return {'status': 'completed', 'exit_code': 0}

        def output(self, job, cursor):
            return {'text': '', 'cursor': cursor, 'offset': cursor}

    class CompletedContainer(CompletedRunner):
        def start(self, argv, workspace, **kwargs):
            (workspace / artifact).write_text(payload)
            return {'workspace': str(workspace), 'task_id': kwargs['task_id']}

    class CompletedRemote(CompletedRunner):
        def upload_workspace(self, local, remote):
            pass

        def start(self, argv, workdir, **kwargs):
            return {'workdir': workdir, 'task_id': kwargs['task_id']}

        def observe(self, job, cursor):
            return {'files': [], 'cursor': cursor, 'has_more': False}

        def fetch(self, remote, target):
            assert remote.endswith('/' + artifact)
            Path(target).write_text(payload)

    config = {'command': ['true'], 'metrics_file': artifact}
    if backend == 'container':
        monkeypatch.setattr('runners.container.ContainerRunner', CompletedContainer)
        execute = execute_container
    else:
        monkeypatch.setattr('runners.remote.RemoteRunner', CompletedRemote)
        config['remote'] = {'hostname': 'example.invalid', 'username': 'test',
                            'workdir': '/remote/work', 'outputs': [artifact]}
        execute = execute_remote

    if invalid:
        with pytest.raises(ValueError, match='Duplicate JSON key'):
            execute(config, workspace, output, require_metrics=require_metrics)
    else:
        result = execute(config, workspace, output, require_metrics=require_metrics)
        assert result['score'] == 42
        assert result['nested'] == [{'a': 1}, {'a': 2}]
        assert result['command_exit_code'] == 0
    assert (workspace / artifact).read_text() == payload
    receipt = json.loads((output / f'{backend}_result.json').read_text())
    assert receipt['status'] == 'completed' and receipt['exit_code'] == 0
    if invalid:
        assert not (output / 'metrics.json').exists()
