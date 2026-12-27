"""Real local API/database checks for editable planning and 200-node batches."""
import os,subprocess,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]

def check_edited_trial_scope(client):
    from services.api.db import Session, Project, TaskRun, uid, now

    objective = {'metric': 'score', 'direction': 'max'}
    signature = {'dataset': 'A', 'dataset_version': 'v1', 'split': 'test',
                 'evaluation_protocol': 'fixed', 'metric': 'score',
                 'statistical_unit': 'object', 'budget': {'evaluations': 10}}
    with Session.begin() as session:
        project = Project(name='Edited trial scope', goal='Compare scores',
                          config={'objective': objective, 'verification_policy': 'optional'})
        session.add(project)
        session.flush()
        project_id = project.id
        ids = []
        for score, config in [
            (1, {'comparison_signature': signature}),
            (99, {'comparison_signature': {**signature, 'dataset': 'B'}}),
            (75, {'comparison_signature': {**signature, 'budget': {'evaluations': 20}}}),
            (50, {**signature, 'budget': {'evaluations': 30}}),
            (2, {'comparison_signature': signature}),
        ]:
            run = TaskRun(project_id=project.id, request_id=uid(), kind='command',
                          status='completed', started_at=now(), finished_at=now(),
                          created_at=f'2026-01-01T00:00:0{len(ids)}+00:00',
                          config={**config, 'project_goal': project.goal},
                          metrics={'score': score})
            session.add(run)
            session.flush()
            ids.append(run.id)

    def trials():
        response = client.get(f'/api/projects/{project_id}/research')
        response.raise_for_status()
        return {row['run_id']: row for row in response.json()['trials']}

    before = trials()
    for rid in ids[:4]:
        assert before[rid]['disposition'] == 'baseline'
    for rid in ids[1:3]:
        client.patch(f'/api/runs/{rid}/configuration', json={'comparison_signature': signature}).raise_for_status()
    client.patch(f'/api/runs/{ids[3]}/configuration', json={'budget': signature['budget']}).raise_for_status()
    client.patch(f'/api/runs/{ids[0]}/configuration', json={'timeout': 120}).raise_for_status()
    client.patch(f'/api/runs/{ids[4]}/configuration', json={'budget': {'seconds': 90}}).raise_for_status()
    after = trials()
    for rid in ids[1:4]:
        assert after[rid]['value'] == before[rid]['value']
        assert not after[rid]['comparison_eligible']
        assert after[rid]['comparator_run_id'] is None
        assert not after[rid]['conditions']
    assert after[ids[0]]['comparison_eligible']
    assert after[ids[0]]['conditions'] == before[ids[0]]['conditions']
    assert after[ids[4]]['disposition'] == 'improved'
    assert after[ids[4]]['comparator_run_id'] == ids[0]
    compared = client.post('/api/experiments/compare', json={'run_ids': ids[:2]})
    compared.raise_for_status()
    assert not compared.json()['directly_comparable']
    assert not compared.json()['declarations'][1]['signature']
    assert 'changed after execution' in compared.json()['reason']


def test_runtime_api_isolated(tmp_path):
 env={**os.environ,'FOREST_DATABASE_URL':'sqlite:///'+str(tmp_path/'api.db'),'FOREST_DATA_DIR':str(tmp_path/'data'),'FOREST_MODEL':'','PYTHONPATH':str(ROOT)}
 p=subprocess.run([sys.executable,__file__,'run'],cwd=ROOT,env=env,capture_output=True,text=True,timeout=120)
 assert p.returncode==0,p.stdout+p.stderr

if __name__=='__main__':
 from fastapi.testclient import TestClient
 from services.api.main import app
 from services.api.db import Session,Project,TaskRun,uid
 from research.planning.loop import apply_plan
 with TestClient(app) as c:
  check_edited_trial_scope(c)
  p=c.post('/api/projects',json={'name':'Real graph scalability check','goal':'Execute user-defined experiments','mode':'manual'}).json();pid=p['id']
  assert p['budget']=={'allow_paid':False}
  g=c.get(f'/api/projects/{pid}/graph').json();bid=g['branches'][0]['id']
  commands=[{'operation':'add_node','params':{'id':f'n{i}','title':f'Task {i}','type':'implementation','instructions':'Read and process real input files','config':{'kind':'agent'},'branch_id':bid,**({'parent_id':f'n{i-1}'} if i else {})}} for i in range(200)]
  body={'request_id':'actual-batch','expected_revision':0,'commands':commands}
  r=c.post(f'/api/projects/{pid}/graph/batch',json=body);assert r.status_code==200,r.text
  assert r.json()['node_count']==200
  assert c.post(f'/api/projects/{pid}/graph/batch',json=body).json()==r.json()
  page=c.get(f'/api/projects/{pid}/graph/page?offset=100&limit=40').json();assert len(page['nodes'])==40
  g=c.get(f'/api/projects/{pid}/graph').json();assert len(g['edges'])==199
  positions={f'n{i}':{'x':i*5,'y':i*3} for i in range(200)}
  layout=c.post(f'/api/projects/{pid}/graph/batch',json={'request_id':'atomic-layout','expected_revision':g['revision'],'commands':[{'operation':'edit_node','targets':list(positions),'params':{'positions':positions}}]})
  assert layout.status_code==200,layout.text
  moved=c.get(f'/api/projects/{pid}/graph').json();assert moved['revision']==g['revision']+1
  assert {n['id']:n['position'] for n in moved['nodes'] if n['id'] in positions}==positions
  undo=c.post(f'/api/projects/{pid}/graph/commands',json={'request_id':uid(),'expected_revision':moved['revision'],'operation':'undo'});assert undo.status_code==200,undo.text;assert len(undo.json()['graph']['nodes'])==200
  undo=c.post(f'/api/projects/{pid}/graph/commands',json={'request_id':uid(),'expected_revision':undo.json()['graph']['revision'],'operation':'undo'});assert undo.status_code==200,undo.text;assert len(undo.json()['graph']['nodes'])==0
  c.post(f'/api/projects/{pid}/research/start',json={'autonomous':True}).raise_for_status()
  with Session() as s:current=s.get(Project,pid).revision
  try: apply_plan(pid,'validation',{'action':'completed','rationale':'No observed scientific outputs','commands':[]},current)
  except ValueError as e: assert 'evidence' in str(e)
  else: raise AssertionError('Unmeasured completion was accepted')
  proposed={'action':'continue','rationale':'Implement a real baseline before comparing candidates','commands':[{'operation':'add_node','params':{'id':'real-work','type':'implementation','title':'Implement baseline','instructions':'Read project inputs and implement a baseline','config':{'kind':'agent'},'branch_id':bid}}]}
  result=apply_plan(pid,'validation',proposed,current);assert result['applied_commands']==1
  state=c.get(f'/api/projects/{pid}/research').json();assert len(state['decisions'])==1
  objective=c.patch(f'/api/projects/{pid}/objective',json={'metric':'accuracy','direction':'max'});assert objective.status_code==200,objective.text
  assert c.get(f'/api/projects/{pid}/research').json()['objective']['direction']=='max'
  invalid_objective=c.patch(f'/api/projects/{pid}/objective',json={'metric':'accuracy','direction':'sideways'});assert invalid_objective.status_code==422
  with Session.begin() as s:
   queued=TaskRun(project_id=pid,request_id=uid(),kind='command',status='queued',config={'command':['true']},output_path='runs/real-control-check');s.add(queued);s.flush();rid=queued.id
  paused=c.post(f'/api/projects/{pid}/research/pause',json={});assert paused.status_code==200,paused.text;assert paused.json()['process_control_errors']==[]
  with Session() as s:assert s.get(TaskRun,rid).status=='paused'
  resumed=c.post(f'/api/projects/{pid}/research/start',json={'autonomous':False});assert resumed.status_code==200,resumed.text;assert resumed.json()['process_control_errors']==[]
  with Session() as s:assert s.get(TaskRun,rid).status=='queued'
  stopped=c.post(f'/api/projects/{pid}/research/stop',json={});assert stopped.status_code==200,stopped.text;assert stopped.json()['process_control_errors']==[]
  with Session() as s:assert s.get(TaskRun,rid).status=='cancelled'
  from services.worker.scheduler import enqueue
  with Session.begin() as s:
   limited=enqueue(s,pid,'command',{'command':['true'],'budget':{'seconds':7200}});assert limited.config['timeout']==7200
   unlimited=enqueue(s,pid,'command',{'command':['true'],'budget':{'seconds':7200},'timeout':None});assert unlimited.config['timeout'] is None
  writing=c.post(f'/api/projects/{pid}/writing/review',json={'source':'Unfortunately, the method merely reduces error.'});assert writing.status_code==200,writing.text
  invalid=c.post(f'/api/projects/{pid}/protocol/validate',json={});assert invalid.status_code==422,invalid.text
  print('Real graph batch, one-step undo, planning evidence checks and writing API passed')
