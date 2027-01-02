import sys
import types

import pytest


def _stub_missing_posix_modules():
    if sys.platform != 'win32':
        return
    for name in ('fcntl', 'termios', 'pty'):
        sys.modules.setdefault(name, types.ModuleType(name))
    multipart = types.ModuleType('python_multipart')
    multipart.__version__ = '0.0.13'
    sys.modules.setdefault('python_multipart', multipart)


def test_cleanup_retains_confirmation_run_required_by_active_acceptance_contract(tmp_path, monkeypatch):
    _stub_missing_posix_modules()
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker

    from services.api import main
    from services.api.db import Base, Project, TaskRun

    engine = create_engine(
        f"sqlite:///{tmp_path / 'cleanup.sqlite'}",
        connect_args={'check_same_thread': False},
    )
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(engine, expire_on_commit=False)
    old = '2000-01-01T00:00:00+00:00'
    with TestSession.begin() as session:
        session.add(Project(id='project-1', name='Retention fixture'))
        session.add(TaskRun(
            id='source-run', project_id='project-1', request_id='source',
            kind='command', status='completed', finished_at=old,
            output_path='out-source',
        ))
        session.add(TaskRun(
            id='confirmation-run', project_id='project-1', request_id='confirmation',
            kind='command', status='completed', finished_at=old,
            output_path='out-confirmation',
        ))
        session.add(TaskRun(
            id='handoff-run', project_id='project-1', request_id='handoff',
            kind='command', status='queued', output_path='out-handoff',
            dependencies=['source-run'],
            config={
                'run_ids': ['source-run'],
                'acceptance_contract': {
                    'purpose': 'major_claim',
                    'confirmation_run_ids': ['confirmation-run'],
                },
            },
        ))

    project_dir = tmp_path / 'projects' / 'project-1'
    for name in ('out-source', 'out-confirmation', 'out-handoff'):
        (project_dir / name).mkdir(parents=True)

    monkeypatch.setattr(main, 'Session', TestSession)
    monkeypatch.setattr(main, 'project_dir', lambda project_id: tmp_path / 'projects' / project_id)

    assert main.cleanup({'project_id': 'project-1', 'days': 0}) == {'deleted_runs': 0}
    with TestSession() as session:
        remaining = {run.id for run in session.scalars(select(TaskRun))}
    assert remaining == {'source-run', 'confirmation-run', 'handoff-run'}
