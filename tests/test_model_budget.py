"""Real database concurrency and accounting checks; no model or HTTP substitution."""
import os
from pathlib import Path
import subprocess
import sys

ROOT=Path(__file__).resolve().parents[1]

def test_shared_budget_concurrency_and_unknown_usage(tmp_path):
    env={**os.environ,'FOREST_DATABASE_URL':'sqlite:///'+str(tmp_path/'budget.db'),'FOREST_DATA_DIR':str(tmp_path/'data'),'PYTHONPATH':str(ROOT)}
    result=subprocess.run([sys.executable,__file__,'check'],cwd=ROOT,env=env,capture_output=True,text=True,timeout=30)
    assert result.returncode==0,result.stdout+result.stderr

def test_long_request_history_is_aggregated_without_loading_models(tmp_path):
    env = {**os.environ, 'FOREST_DATABASE_URL': 'sqlite:///' + str(tmp_path / 'history.db'),
           'FOREST_DATA_DIR': str(tmp_path / 'data'), 'PYTHONPATH': str(ROOT)}
    result = subprocess.run([sys.executable, __file__, 'history'], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_retired_provider_rejects_new_requests_but_settles_existing_ones(tmp_path):
    env = {**os.environ, 'FOREST_DATABASE_URL': 'sqlite:///' + str(tmp_path / 'retired.db'),
           'FOREST_DATA_DIR': str(tmp_path / 'data'), 'PYTHONPATH': str(ROOT)}
    result = subprocess.run([sys.executable, __file__, 'retired'], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def check_retired_provider():
    import pytest
    from services.api.db import ModelRequest, Project, Provider, Session, TaskRun, asdict, migrate, uid
    from research.agents.budget import BudgetExceeded, make_request_guard, usage_summary

    migrate()
    pricing = {'input_per_million': 1, 'output_per_million': 1}
    with Session.begin() as session:
        project = Project(name='Retirement accounting test', budget={'allow_paid': True, 'cost_usd': 1})
        provider = Provider(name='Provider to retire', kind='openai', base_url='https://example.invalid/v1',
                            model='test-model', status='connected', allow_paid=True,
                            config={'budget_usd': 1, 'pricing': pricing})
        session.add_all([project, provider])
        session.flush()
        run = TaskRun(project_id=project.id, request_id=uid(), kind='agent', status='running')
        session.add(run)
        session.flush()
        snapshot = {**asdict(provider, True), '_usage_context': {'project_id': project.id, 'run_id': run.id}}

    guard = make_request_guard(snapshot)
    before = {'phase': 'before', 'model': snapshot['model'], 'pricing': pricing,
              'max_output_tokens': 1, 'input_bytes': 0}
    delivered = guard(before)
    failed = guard(before)

    # The retirement endpoint marks this row retired, while the running task
    # still holds the active provider snapshot and its existing reservations.
    with Session.begin() as session:
        session.get(Provider, snapshot['id']).status = 'retired'

    with pytest.raises(BudgetExceeded, match='retired'):
        guard(before)
    assert usage_summary(snapshot['id'])['request_count'] == 2

    guard({'phase': 'after', 'reservation': delivered,
           'usage': {'input_tokens': 2, 'output_tokens': 1}})
    guard({'phase': 'error', 'reservation': failed, 'ambiguous': False})
    with Session() as session:
        assert session.get(ModelRequest, delivered).status == 'settled'
        assert session.get(ModelRequest, delivered).estimated_microusd == 3
        assert session.get(ModelRequest, failed).status == 'rejected'
    assert usage_summary(snapshot['id'])['reserved_usd'] == 0


def check_long_request_history():
    import pytest
    from sqlalchemy import event
    from services.api.db import ModelRequest, Provider, Session, asdict, migrate
    from research.agents.budget import BudgetExceeded, make_request_guard, usage_summary

    migrate()
    pricing = {'input_per_million': 1, 'output_per_million': 1}
    with Session.begin() as session:
        record = Provider(name='Usage history', kind='openai', base_url='https://example.org/v1',
                          model='history-test', allow_paid=True,
                          config={'budget_usd': .055, 'pricing': pricing})
        session.add(record)
        session.flush()
        provider = asdict(record, True)
        for values in (
            {'status': 'settled', 'estimated_microusd': 2500},
            {'status': 'reserved', 'reserved_microusd': 7},
            {'status': 'uncertain', 'reserved_microusd': 11},
            {'status': 'completed', 'details': {'cost_source': 'unpriced_local_provider'}},
            {'status': 'rejected', 'reserved_microusd': 99, 'details': {'cost_source': 'unknown'}},
        ):
            session.add(ModelRequest(provider_id=record.id, model=record.model,
                                     created_at='2026-01-01T00:00:00+00:00', **values))
        for index in range(100):
            session.add(ModelRequest(provider_id=record.id, model=record.model, status='settled',
                                     estimated_microusd=500, request_id=f'recent-{index:03}',
                                     created_at=f'2026-01-02T00:{index // 60:02}:{index % 60:02}+00:00'))

    loaded = []

    def track_load(request, context):
        loaded.append(request.id)

    event.listen(ModelRequest, 'load', track_load)
    try:
        summary = usage_summary(provider['id'])
        assert summary['request_count'] == 105
        assert summary['known_cost_usd'] == .0525
        assert summary['estimated_cost_usd'] is None
        assert summary['unknown_cost_requests'] == 1
        assert summary['uncertain_requests'] == 1
        assert summary['reserved_usd'] == .000018
        assert summary['cost_source'] == 'mixed_known_and_unknown'
        assert [row['request_id'] for row in summary['requests']] == [
            f'recent-{index:03}' for index in reversed(range(100))]
        assert len(loaded) == 100, f'Usage loaded {len(loaded)} ledger rows'
        loaded.clear()

        guard = make_request_guard(provider)
        request = {'phase': 'before', 'model': 'history-test', 'input_bytes': 0,
                   'max_output_tokens': 1, 'pricing': pricing}
        assert guard(request)
        with pytest.raises(BudgetExceeded, match='Provider API budget cannot reserve'):
            guard(request)
        assert not loaded, f'Reservation loaded {len(loaded)} ledger rows'
    finally:
        event.remove(ModelRequest, 'load', track_load)


if __name__=='__main__':
    if sys.argv[1] == 'retired':
        check_retired_provider()
        sys.exit(0)
    if sys.argv[1] == 'history':
        check_long_request_history()
        sys.exit(0)
    from concurrent.futures import ThreadPoolExecutor
    from services.api.db import migrate,Session,Provider,asdict
    from research.agents.budget import make_request_guard,usage_summary,BudgetExceeded
    migrate()
    pricing={'input_per_million':1,'output_per_million':1,'cached_input_per_million':.1,'currency':'USD'}
    with Session.begin() as s:
        p=Provider(name='Database accounting test',kind='openai',base_url='https://api.openai.com/v1',model='accounting-input',allow_paid=True,config={'budget_usd':.010245,'pricing':pricing})
        s.add(p);s.flush();provider=asdict(p,True)
    guard=make_request_guard(provider)
    event={'phase':'before','model':'accounting-input','input_bytes':0,'max_output_tokens':1,'pricing':pricing}
    def reserve(_):
        try:return guard(event)
        except BudgetExceeded:return None
    with ThreadPoolExecutor(max_workers=12) as pool:
        accepted=[x for x in pool.map(reserve,range(32)) if x]
    assert len(accepted)==5,accepted
    status=usage_summary(provider['id']);assert abs(status['reserved_usd']-.010245)<1e-10 and status['remaining_usd']==0
    # Unknown post-send usage retains the reservation; it never becomes free.
    guard({'phase':'error','reservation':accepted[0],'ambiguous':True,'http_status':503})
    assert usage_summary(provider['id'])['uncertain_requests']==1
    assert reserve(0) is None
    # An explicit rejected request releases exactly its reservation.
    guard({'phase':'error','reservation':accepted[1],'ambiguous':False,'http_status':429})
    assert reserve(0) is not None
    # Settling known token counts uses configured rates, never an invoice claim.
    guard({'phase':'after','reservation':accepted[2],'usage':{'input_tokens':100,'cached_input_tokens':50,'output_tokens':20},'request_id':'accounting-unit-input'})
    status=usage_summary(provider['id']);assert abs(status['estimated_cost_usd']-.000075)<1e-10,status
    guard({'phase':'after','reservation':accepted[2],'usage':{'input_tokens':100,'output_tokens':20}})
    assert usage_summary(provider['id'])['estimated_cost_usd']==status['estimated_cost_usd']
    with Session.begin() as s:s.get(Provider,provider['id']).allow_paid=False
    assert reserve(0) is None
    print('Concurrent shared reservations, ambiguous usage, rejection release and idempotent settlement passed')
