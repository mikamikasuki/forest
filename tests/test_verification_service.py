"""Actual HTTP/process verification admission and artifact-scope regressions."""
import json
import subprocess
import sys

import pytest

from test_worker import Harness, wait_until
from test_research_verification_workflow import add_node, arithmetic_command, verification_config


@pytest.fixture(scope='module')
def verification_worker(tmp_path_factory):
    harness=Harness(tmp_path_factory.mktemp('verification-service'))
    try:
        harness.start_api(); harness.start_worker()
        yield harness
    finally:
        harness.cleanup()


def project(h, required=False):
    return h.request('POST','/api/projects',json={'name':'Scoped actual verification','mode':'manual',
        'budget':{'max_runs':30,'seconds':120,'allow_paid':False},
        'config':{'publication_profile':{'id':'operational'},'verification_policy':'required' if required else 'optional'}})


def produced(h,p,n=500):
    node=add_node(h,p,type='experiment',title='Actual sum',config={'kind':'experiment','command':arithmetic_command(n)})
    run=h.launch(node); assert h.terminal(run)['status']=='completed'
    return node,run


def verified(h,p,node,n=500):
    verifier=add_node(h,p,type='verification',title='Actual independent formula',config=verification_config(node,n))
    run=h.launch(verifier); assert h.terminal(run)['status']=='completed'
    assert h.request('GET',f"/api/runs/{run['id']}/verification")['verification_status']=='accepted'
    return verifier,run


def waiting(h,run):
    return wait_until(lambda:(value if (value:=h.run(run))['status']=='waiting_input' else None))


def test_raw_data_verification_refuses_partition_dependent_identity(verification_worker):
    h = verification_worker
    p = project(h)
    script = (
        "from pathlib import Path; import json; "
        "Path('data.csv').write_text('id,measurement,split,value\\ns1,0,train,1\\ns1,1,test,2\\n'); "
        "Path('units.json').write_text(json.dumps({'units': {'measurement': 'dimensionless', 'value': 'kg'}})); "
        "Path('metrics.json').write_text(json.dumps({'score': 3}))"
    )
    producer = add_node(h, p, type='experiment', title='Actual split rows',
                        config={'kind': 'experiment', 'command': [sys.executable, '-c', script]})
    source = h.launch(producer)
    assert h.terminal(source)['status'] == 'completed'
    body = {
        'project_id': p['id'], 'request_id': 'invalid-split-identity',
        'verification': {'producer_node_id': producer['id'], 'checks': [{
            'id': 'raw', 'kind': 'data_contract', 'source': 'data.csv', 'units_file': 'units.json',
            'columns': {'id': {'type': 'string', 'nullable': False},
                        'measurement': {'type': 'integer', 'nullable': False, 'unit': 'dimensionless'},
                        'split': {'type': 'string', 'nullable': False},
                        'value': {'type': 'number', 'nullable': False, 'unit': 'kg'}},
            'identity_columns': ['id', 'measurement'],
            'split': {'column': 'split', 'identity_columns': ['id', 'split'],
                      'expected_counts': {'train': 1, 'test': 1}},
        }]},
    }
    response = h.client.post('/api/verification/run', json=body)
    assert response.status_code == 422, response.text
    assert 'Split identity columns must not include the split column' in response.text

    # Correcting the editable configuration permits verification but does not
    # authorize the leaking observations: the actual worker rejects the data.
    body['request_id'] = 'valid-split-identity'
    body['verification']['checks'][0]['split']['identity_columns'] = ['id']
    run = h.request('POST', '/api/verification/run', json=body)
    assert h.terminal(run)['status'] == 'completed'
    state = h.request('GET', f"/api/runs/{source['id']}/verification")
    assert state['verification_status'] == 'rejected', state
    assert any(issue['check'] == 'split_leakage'
               for verification in state['verifications']
               for check in verification['checks'] for issue in check.get('issues', []))


def test_both_artifacts_edited_cannot_reuse_execution(verification_worker):
    h=verification_worker; p=project(h); node,source=produced(h,p); verifier,checked=verified(h,p,node)
    for run in (source,checked):
        subprocess.run(arithmetic_command(501),cwd=h.output(run)/'workspace',check=True)
    value=h.request('GET',f"/api/runs/{source['id']}/verification")
    assert value['verification_status']=='inconclusive',value
    assert value['verifications'][0]['checks'][0]['status']=='accepted'
    assert 'changed' in value['verifications'][0]['reason']


def test_unrelated_accepted_verifier_cannot_authorize_input(verification_worker):
    h=verification_worker; p=project(h); first,source=produced(h,p); other,_=produced(h,p,10)
    verifier,_=verified(h,p,other,10)
    consumer=add_node(h,p,type='analysis',title='Consume actual first output',
        config={'kind':'command','required_verification':[verifier['id']],
                'command':[sys.executable,'-c',"from pathlib import Path; Path('should-not-run.txt').write_text('ran')"]},
        inputs=[{'node_id':first['id'],'path':'metrics.json','destination':'input.json'}])
    run=h.launch(consumer); stopped=waiting(h,run)
    assert stopped['resource']['blocked_reason']=='verification_required',stopped
    assert not (h.output(run)/'workspace'/'should-not-run.txt').exists()
    h.request('POST',f"/api/runs/{run['id']}/cancel",json={})


def test_csv_check_does_not_authorize_unchecked_metrics_or_paper(verification_worker):
    h=verification_worker; p=project(h,required=True)
    producer=add_node(h,p,type='experiment',title='Actual observations and measured result',config={
        'kind':'experiment','command':[sys.executable,'-c',"import json; from pathlib import Path; "
            "Path('observations.csv').write_text('unit,value\\na,1\\nb,2\\n'); "
            "Path('metrics.json').write_text(json.dumps({'score':3}))"]})
    source=h.launch(producer); assert h.terminal(source)['status']=='completed'
    verifier=add_node(h,p,type='verification',title='Observation integrity only',config={
        'kind':'verification','verification':{'producer_node_id':producer['id'],'checks':[{
            'id':'source-rows','kind':'csv_integrity','source':'observations.csv',
            'required_columns':['unit','value'],'unique_by':['unit'],'numeric_columns':['value']}]}})
    checked=h.launch(verifier); assert h.terminal(checked)['status']=='completed'
    result=h.request('GET',f"/api/runs/{source['id']}/verification")
    assert result['verification_status']=='accepted',result
    assert result['check_scope_paths']==['observations.csv'] and result['numerical_scope']==[]
    consumer=add_node(h,p,type='analysis',title='Unchecked numerical input',
        config={'kind':'command','command':['true']},inputs=[{'node_id':producer['id'],'path':'metrics.json'}])
    run=h.launch(consumer); assert waiting(h,run)['resource']['blocked_reason']=='verification_scope'
    h.request('POST',f"/api/runs/{run['id']}/cancel",json={})
    paper=h.request('POST',f"/api/papers/{p['id']}/generate",json={'run_ids':[source['id']]})
    stopped=waiting(h,paper)
    assert stopped['resource']['blocked_reason']=='verification_scope',stopped
    assert not (h.output(paper)/'paper').exists()
    h.request('POST',f"/api/runs/{paper['id']}/cancel",json={})


def test_numeric_check_requires_actual_command_not_prepared_pass(verification_worker):
    h=verification_worker; p=project(h); producer,source=produced(h,p)
    config=verification_config(producer); config.pop('command')
    verifier=add_node(h,p,type='verification',title='No actual rerun',config=config)
    run=h.launch(verifier); assert h.terminal(run)['status']=='completed'
    value=h.request('GET',f"/api/runs/{run['id']}/verification")
    assert value['verification_status']=='inconclusive',value
    assert 'execution receipt' in value['reason']
    spoof=h.client.post('/api/verification/run',json={'project_id':p['id'],**verification_config(producer),
        'verification_status':'accepted'})
    assert spoof.status_code==422,spoof.text


def test_standalone_verification_current_config_and_idempotency(verification_worker):
    h=verification_worker; p=project(h); producer,source=produced(h,p)
    body={'project_id':p['id'],'request_id':'standalone-actual',**verification_config(producer)}
    run=h.request('POST','/api/verification/run',json=body); assert h.terminal(run)['status']=='completed'
    assert h.request('GET',f"/api/runs/{source['id']}/verification")['verification_status']=='accepted'
    assert h.request('POST','/api/verification/run',json=body)['id']==run['id']
    conflict={**body,'verification':{**body['verification'],'checks':[{**body['verification']['checks'][0],'pointers':['/different']}]}}
    assert h.client.post('/api/verification/run',json=conflict).status_code==409
    h.request('PATCH',f"/api/runs/{run['id']}/configuration",json={'verification':conflict['verification']})
    assert h.request('GET',f"/api/runs/{run['id']}/verification")['verification_status']=='inconclusive'


def test_worker_completion_lock_preserves_service_verification_receipt(verification_worker):
    h=verification_worker; p=project(h); producer,source=produced(h,p); verifier,checked=verified(h,p,producer)
    script = r'''import sys, threading
from services.api.db import Session, TaskRun
from services.api.verification import finish_verification
from services.worker.scheduler import _lock_project
import services.api.verification as verification

project_id, run_id = sys.argv[1:]
with Session.begin() as session:
    run = session.get(TaskRun, run_id)
    resource = dict(run.resource)
    resource.pop('verification_receipt', None)
    resource['verification_status'] = 'inconclusive'
    resource.pop('verification', None)
    run.resource = resource

loaded = threading.Event()
release_monitor = threading.Event()
evaluated = threading.Event()
errors = []
original_evaluate = verification._evaluate
def observe_evaluation(session, run, *, execution=False):
    result = original_evaluate(session, run, execution=execution)
    evaluated.set()
    return result
verification._evaluate = observe_evaluation

def monitor_transaction():
    try:
        with Session.begin() as session:
            _lock_project(session, project_id)
            run = session.get(TaskRun, run_id)
            run.resource = {**run.resource, 'elapsed_seconds': 1.25,
                            'worker_monitor_marker': 'committed'}
            loaded.set()
            if not release_monitor.wait(10):
                raise RuntimeError('test did not release the worker transaction')
    except BaseException as exc:
        errors.append(exc)

def service_transaction():
    try:
        finish_verification(run_id)
    except BaseException as exc:
        errors.append(exc)

monitor = threading.Thread(target=monitor_transaction)
monitor.start()
assert loaded.wait(5), 'worker did not acquire the project/run lock'
service = threading.Thread(target=service_transaction)
service.start()
try:
    assert not evaluated.wait(.25), 'verification read the stale run resource while worker completion held the lock'
finally:
    release_monitor.set()
monitor.join(5); service.join(10)
assert not monitor.is_alive() and not service.is_alive(), 'concurrent writers did not finish'
assert not errors, repr(errors)
'''
    subprocess.run([sys.executable,'-c',script,p['id'],checked['id']],cwd=h.directory,env=h.env,
                   check=True,timeout=15,capture_output=True,text=True)
    value=h.request('GET',f"/api/runs/{checked['id']}")
    assert value['resource']['worker_monitor_marker']=='committed',value
    assert h.request('GET',f"/api/runs/{checked['id']}/verification")['verification_status']=='accepted'


def test_deleted_producer_is_inconclusive(verification_worker):
    h=verification_worker; p=project(h); producer,source=produced(h,p); verifier,checked=verified(h,p,producer)
    graph=h.request('GET',f"/api/projects/{p['id']}/graph")
    h.request('POST',f"/api/projects/{p['id']}/graph/commands",json={
        'expected_revision':graph['revision'],'request_id':'delete-checked-producer','operation':'delete_node',
        'targets':[producer['id']],'params':{'strategy':'reconnect'}})
    state=h.request('GET',f"/api/runs/{checked['id']}/verification")
    assert state['verification_status']=='inconclusive',state


def test_partial_numeric_scope_does_not_authorize_whole_json(verification_worker):
    h=verification_worker; p=project(h,required=True)
    producer=add_node(h,p,type='experiment',title='Multiple actual numerical fields',config={
        'kind':'experiment','command':[sys.executable,'-c',"import json; from pathlib import Path; "
            "Path('metrics.json').write_text(json.dumps({'score':41791750,'unchecked_effect':999}))"]})
    source=h.launch(producer); assert h.terminal(source)['status']=='completed'
    verifier,checked=verified(h,p,producer)
    state=h.request('GET',f"/api/runs/{source['id']}/verification")
    assert state['numerical_scope'][0]['pointers']==['/score']
    paper=h.request('POST',f"/api/papers/{p['id']}/generate",json={'run_ids':[source['id']]})
    stopped=waiting(h,paper)
    assert stopped['resource']['blocked_reason']=='verification_scope'
    assert stopped['resource']['verification_gate']['numerical_coverage']['missing_pointers']==['/unchecked_effect']
    h.request('POST',f"/api/runs/{paper['id']}/cancel",json={})
    consumer=add_node(h,p,type='analysis',title='Whole JSON carries unchecked fields',
        config={'kind':'command','command':['true'],'required_verification':[verifier['id']]},
        inputs=[{'node_id':producer['id'],'path':'metrics.json'}])
    run=h.launch(consumer)
    assert waiting(h,run)['resource']['verification_gate']['numerical_coverage']['missing_pointers']==['/unchecked_effect']
    h.request('POST',f"/api/runs/{run['id']}/cancel",json={})


def test_numerical_coverage_pointers_compare_recorded_and_current_leaves():
    from research.validation.metrics import metric_pointer, numerical_coverage_pointers, recorded_metric_numbers
    assert metric_pointer('unverified') == '/unverified'
    assert metric_pointer('/nested/score') == '/nested/score'
    current = {'/score': 1}
    recorded = recorded_metric_numbers({'score': 1, 'unverified': 99}, current)
    assert recorded == {'/score': 1, '/unverified': 99}
    assert numerical_coverage_pointers(current, recorded, {'/score'}, objective_metric='unverified') == (
        ['/unverified'], ['/unverified'])
    assert numerical_coverage_pointers({'/score': 1, '/extra': 2}, recorded, {'/score', '/extra'}, objective_metric='unverified') == (
        ['/unverified'], ['/extra', '/unverified'])
    command = recorded_metric_numbers(
        {'command_exit_code': 0, 'elapsed': 1.2, 'score': 1, 'count': 5},
        {'/score': 1, '/count': 5}, strip_command_metadata=True)
    assert command == {'/score': 1, '/count': 5}


def test_deleted_objective_metric_stays_ineligible_after_fresh_verification(verification_worker):
    h=verification_worker
    p=h.request('POST','/api/projects',json={'name':'Deleted objective metric','mode':'manual',
        'budget':{'max_runs':20,'seconds':120,'allow_paid':False},
        'config':{'verification_policy':'required','publication_profile':{'id':'operational'},
                  'objective':{'metric':'unverified','direction':'max'}}})
    declared={'dataset':'fixture','dataset_version':'1','split':'test',
        'evaluation_protocol':'fixed','metric':{'name':'unverified','unit':'score','aggregation':'max'},
        'statistical_unit':'unit','budget':{'evaluations':1}}
    producer=add_node(h,p,type='experiment',title='Measured objective and score',config={
        'kind':'experiment','comparison_signature':declared,'command':[sys.executable,'-c',
        "import json; from pathlib import Path; "
        "Path('metrics.json').write_text(json.dumps({'score':1,'unverified':99}))"]})
    source=h.launch(producer); assert h.terminal(source)['status']=='completed'
    metrics_path=f"{source['output_path']}/workspace/metrics.json"
    h.request('PUT',f"/api/projects/{p['id']}/file",json={'path':metrics_path,'content':json.dumps({'score':1})})
    verifier,checked=verified(h,p,producer,1)
    state=h.request('GET',f"/api/projects/{p['id']}/research")
    row=next(item for item in state['trials'] if item['run_id']==source['id'])
    assert row['verification_status']=='accepted'
    assert row['numerical_verification']['missing_pointers']==['/unverified']
    assert row['numerical_verification']['ready'] is False
    assert row['comparison_eligible'] is False


def test_reverified_edited_file_cannot_promote_old_recorded_numbers(verification_worker):
    h=verification_worker; p=project(h,required=True); producer,source=produced(h,p)
    subprocess.run(arithmetic_command(501),cwd=h.output(source)/'workspace',check=True)
    verifier,checked=verified(h,p,producer,501)
    paper=h.request('POST',f"/api/papers/{p['id']}/generate",json={'run_ids':[source['id']]})
    stopped=waiting(h,paper)
    coverage=stopped['resource']['verification_gate']['numerical_coverage']
    assert coverage['missing_pointers']==[] and coverage['file_metrics_match'] is False
    assert coverage['recorded_metric_mismatches']==['/score']
    h.request('POST',f"/api/runs/{paper['id']}/cancel",json={})


def test_post_execution_source_configuration_change_requires_new_run(verification_worker):
    h=verification_worker; p=project(h); producer,source=produced(h,p); verifier,checked=verified(h,p,producer)
    h.request('PATCH',f"/api/runs/{source['id']}/configuration",json={'seed':9,'dataset':'different evaluation'})
    changed=h.request('GET',f"/api/runs/{source['id']}/verification")
    assert changed['verification_status']=='inconclusive',changed
    current=h.run(source)
    assert current['resource']['configuration_changed_after_execution'] is True
    rechecked=h.launch(verifier)
    stopped=waiting(h,rechecked)
    assert stopped['resource']['blocked_reason']=='verification_source_changed',stopped
    h.request('POST',f"/api/runs/{rechecked['id']}/cancel",json={})


def test_historical_verifier_completion_preserves_current_producer_verdict(verification_worker):
    h = verification_worker
    p = h.request('POST', '/api/projects', json={
        'name': 'Verification completion ordering', 'mode': 'manual',
        'budget': {'max_runs': 10, 'allow_paid': False},
        'config': {'publication_profile': {'id': 'operational'},
                   'verification_policy': 'optional'},
    })
    producer, first = produced(h, p)
    release = h.directory / ('release-verifier-' + p['id'])
    slow_config = verification_config(producer)
    # Synchronize the real subprocess on a test-owned file rather than
    # relying on a fixed sleep to establish completion order.
    slow_config['command'][2] = (
        "import time\nfrom pathlib import Path\n"
        "Path('verifier-started').touch()\n"
        "deadline = time.monotonic() + 60\n"
        f"while not Path({str(release)!r}).exists():\n"
        "    if time.monotonic() > deadline: raise RuntimeError('release timeout')\n"
        "    time.sleep(0.05)\n"
        + slow_config['command'][2]
    )
    slow_node = add_node(h, p, type='verification', title='Older independent check',
                         config=slow_config)
    slow = h.launch(slow_node)
    try:
        h.running(slow)
        wait_until(lambda: (h.output(slow) / 'workspace/verifier-started').exists())
        second = h.launch(producer)
        assert second['id'] != first['id']
        assert h.terminal(second)['status'] == 'completed'
        _, fast = verified(h, p, producer)

        def current_node():
            graph = h.request('GET', f"/api/projects/{p['id']}/graph")
            return next(node for node in graph['nodes'] if node['id'] == producer['id'])

        before = current_node()
        assert before['verification_status'] == 'accepted', before
        assert before['latest_verification_run_id'] == fast['id']
    finally:
        release.touch()

    assert h.terminal(slow)['status'] == 'completed'
    historical = h.request('GET', f"/api/runs/{slow['id']}/verification")
    assert historical['producer_run_id'] == first['id']
    assert historical['verification_status'] == 'inconclusive'
    authoritative = h.request('GET', f"/api/runs/{second['id']}/verification")
    assert authoritative['verification_status'] == 'accepted'
    after = current_node()
    assert after['latest_run_id'] == second['id']
    assert after['verification_status'] == 'accepted', after
    assert after['latest_verification_run_id'] == fast['id']


@pytest.mark.parametrize('level', ['node', 'run'])
def test_unrun_required_verifier_stops_consumer_at_node_and_run_level(verification_worker, level):
    h=verification_worker; p=project(h); producer,_=produced(h,p)
    verifier=add_node(h,p,type='verification',title='Not yet run',config=verification_config(producer))
    required={'required_verification':[verifier['id']]}
    consumer=add_node(h,p,type='analysis',title='Consume checked output',
        config={'kind':'command','command':[sys.executable,'-c',"from pathlib import Path; Path('consumed.txt').write_text('ran')"],
                **(required if level=='node' else {})},
        inputs=[{'node_id':producer['id'],'path':'metrics.json','destination':'input.json'}])
    response=h.client.post(f"/api/nodes/{consumer['id']}/run",
                           json={'scope':'single','config':required if level=='run' else {}})
    if level=='node':
        assert response.status_code==409 and response.json()['detail']['code']=='INPUT_UNAVAILABLE',response.text
        return
    run=response.json()
    stopped=waiting(h,run)
    assert stopped['resource']['blocked_reason']=='verification_required',stopped
    assert not (h.output(run)/'workspace'/'consumed.txt').exists()
    h.request('POST',f"/api/runs/{run['id']}/cancel",json={})


def test_accepted_run_level_verifier_admits_consumer(verification_worker):
    h=verification_worker; p=project(h); producer,_=produced(h,p); verifier,_=verified(h,p,producer)
    consumer=add_node(h,p,type='analysis',title='Consume checked output',config={'kind':'command','command':['true']},
        inputs=[{'node_id':producer['id'],'path':'metrics.json','destination':'input.json'}])
    run=h.request('POST',f"/api/nodes/{consumer['id']}/run",
                  json={'scope':'single','config':{'required_verification':[verifier['id']]}})
    assert h.terminal(run)['status']=='completed'
