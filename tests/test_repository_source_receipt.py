"""The API reports runner-owned repository provenance, not task-writable files."""
import json
import sys
import types
from types import SimpleNamespace


def _repositories_module():
    # The API package imports POSIX-only modules on non-POSIX test hosts; the
    # route under test does not use them.
    for name in ('fcntl', 'pty', 'termios'):
        if name not in sys.modules:
            module = types.ModuleType(name)
            if name == 'fcntl':
                module.flock = lambda *args: None
                module.lockf = lambda *args: None
                module.LOCK_EX = 2
                module.LOCK_UN = 8
                module.F_GETFD = 1
                module.FD_CLOEXEC = 1
            sys.modules[name] = module
    import services.api.repositories as repositories
    return repositories


def test_completed_run_reports_runner_receipt_over_task_written_manifest(tmp_path, monkeypatch):
    repositories = _repositories_module()
    run_id = 'run-1'
    project_id = 'project-1'
    folder = tmp_path / project_id / 'runs' / run_id
    folder.mkdir(parents=True)
    runner_source = {
        'url': 'https://github.com/example/research.git',
        'requested_ref': 'v1.0',
        'directory': 'source',
        'transport': 'https',
        'commit': 'b' * 40,
    }
    forged_source = {
        'url': 'https://github.com/attacker/replacement.git',
        'requested_ref': 'release-9',
        'directory': 'source',
        'transport': 'https',
        'commit': 'a' * 40,
    }
    # The task can write ../repository.json from its workspace. The runner's
    # durable result receipt contains the source it actually prepared.
    (folder / 'repository.json').write_text(json.dumps(forged_source), encoding='utf-8')
    (folder / 'result.json').write_text(json.dumps({
        'status': 'completed',
        'exit_code': 0,
        'metrics': {'repository_source': runner_source},
    }), encoding='utf-8')
    run = SimpleNamespace(project_id=project_id, output_path=f'runs/{run_id}',
                          status='completed')

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(repositories, 'Session', FakeSession)
    monkeypatch.setattr(repositories, 'get', lambda session, model, ident: run)
    # project_dir(project_id) -> tmp_path/project_id
    monkeypatch.setattr(repositories, 'project_dir', lambda ident: tmp_path / ident)

    response = repositories.repository_manifest(run_id)
    assert response['repository'] == runner_source
