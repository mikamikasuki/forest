"""Cleanup must retain runs referenced by immutable scientific version history."""
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def test_cleanup_retains_goal_evidence_and_evaluation_feedback_runs(tmp_path):
    env = {**os.environ, 'FOREST_DATA_DIR': str(tmp_path / 'data'),
           'FOREST_DATABASE_URL': 'sqlite:///' + str(tmp_path / 'api.db'),
           'FOREST_MODEL': '', 'PYTHONPATH': str(ROOT)}
    result = subprocess.run([sys.executable, __file__], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stdout + result.stderr


if __name__ == '__main__':
    import types
    for name in ('fcntl', 'pty', 'termios'):
        module = types.ModuleType(name)
        module.LOCK_EX, module.LOCK_SH, module.LOCK_NB = 2, 1, 4
        module.flock = lambda *args: None
        sys.modules.setdefault(name, module)
    multipart = types.ModuleType('python_multipart')
    multipart.__version__ = '0.0.20'
    multipart.parse_options_header = lambda *args: ('', {})
    sys.modules.setdefault('python_multipart', multipart)

    from services.api.db import Base, Session, Project, TaskRun, engine
    from services.api.main import cleanup
    from services.research_evolution.models import (
        GoalContractVersion, EvaluationProtocolVersion)

    Base.metadata.create_all(engine)
    old = '2020-01-01T00:00:00+00:00'
    with Session.begin() as session:
        project = Project(name='Retention project')
        session.add(project)
        session.flush()
        goal_run = TaskRun(project_id=project.id, request_id='goal-evidence',
                           status='completed', finished_at=old)
        feedback_run = TaskRun(project_id=project.id, request_id='protocol-feedback',
                               status='completed', finished_at=old)
        unreferenced_run = TaskRun(project_id=project.id, request_id='unreferenced',
                                   status='completed', finished_at=old)
        session.add_all([goal_run, feedback_run, unreferenced_run])
        session.flush()
        session.add_all([
            GoalContractVersion(
                project_id=project.id, revision=1, project_revision=1,
                objective='Keep referenced evidence', reason='Record evidence run',
                evidence_run_ids=[goal_run.id]),
            EvaluationProtocolVersion(
                project_id=project.id, protocol_id='protocol-1', revision=1,
                name='Keep feedback evidence',
                definition={'dataset': 'D', 'split': 'test'},
                reason='Record feedback run', feedback_run_ids=[feedback_run.id]),
        ])
        project_id = project.id
        goal_id, feedback_id, unreferenced_id = goal_run.id, feedback_run.id, unreferenced_run.id

    assert cleanup({'project_id': project_id, 'days': 30}) == {'deleted_runs': 1}
    with Session() as session:
        assert session.get(TaskRun, goal_id) is not None, 'goal evidence run was cleaned'
        assert session.get(TaskRun, feedback_id) is not None, 'protocol feedback run was cleaned'
        assert session.get(TaskRun, unreferenced_id) is None, 'unreferenced run was not cleaned'
