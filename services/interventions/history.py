"""Portable control history without transferring executable authorization."""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from services.api.db import TaskRun, ToolExecution, asdict
from .models import Intervention, InterventionEffect, ActionDecision
from .application import readback

# A portable record is evidence of a past action, never authorization to
# reissue its side effects in the importing/copying project.
EXECUTION_CONTROL_FIELDS = {
    'pending_submission', 'submission_receipts', 'awaited_submission_action_id',
    'submission_admission_error', 'submission_cancel_error',
    'pending_graph_recovery', 'graph_recovery_handoff',
    'graph_recovery_checkpoint_synced', 'graph_recovery_compute_hold',
    'execution_handoff_compute_hold', 'wait_for', 'resume_after',
    'waiting_started_at', 'elapsed_before_wait', 'live_process_pending_dispatch',
    'execution_reconciliation_compute_hold', 'reconciliation_jobs',
    'reconciliation_job', 'reconciliation_cancel_requested', 'reconciliation_cancel_error',
}


class ArchivedToolReceipt(BaseModel):
    """Portable metadata only. Arguments and outputs can contain private file contents."""
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    id: str = Field(min_length=1, max_length=64)
    run_id: str = Field(min_length=1, max_length=64)
    tool: str = Field(min_length=1, max_length=100)
    status: str = Field(min_length=1, max_length=40)
    elapsed: float | None = Field(ge=0)
    created_at: str = Field(max_length=40)
    updated_at: str = Field(max_length=40)
    payload_omitted: Literal[True]

    @field_validator('created_at', 'updated_at')
    @classmethod
    def validate_timestamp(cls, value):
        datetime.fromisoformat(value)
        return value


def validate_history(history):
    from .contracts import InterventionView, DecisionView
    if not isinstance(history, dict): raise ValueError('Intervention history must be an object')
    identifiers = set()
    project_id = history.get('project', {}).get('id')
    def identity(row):
        if row['id'] in identifiers: raise ValueError('Historical identities must be globally unique')
        identifiers.add(row['id'])
        if project_id and row['project_id'] != project_id:
            raise ValueError('Control history belongs to a different project')
    for key, model in (('interventions', InterventionView), ('action_decisions', DecisionView)):
        rows = history.get(key, [])
        if not isinstance(rows, list): raise ValueError(key+' must be an array')
        for row in rows:
            model.model_validate(row)
            identity(row)
            if key == 'interventions':
                for effect in row.get('effects', []):
                    identity(effect)
                    if effect['intervention_id'] != row['id']:
                        raise ValueError('Historical effect belongs to a different intervention')
    receipts = history.get('tool_executions', [])
    if not isinstance(receipts, list):
        raise ValueError('tool_executions must be an array')
    if receipts:
        runs = history.get('runs', [])
        if not isinstance(runs, list) or any(
                not isinstance(run, dict) or not isinstance(run.get('id'), str) for run in runs):
            raise ValueError('Tool receipts require a list of identified runs')
        run_ids = {run['id'] for run in runs}
        if len(run_ids) != len(runs):
            raise ValueError('Tool receipts require unique run IDs')
        for row in receipts:
            receipt = ArchivedToolReceipt.model_validate(row)
            if receipt.run_id not in run_ids:
                raise ValueError('Tool receipt references a run outside the archive')
            if receipt.id in identifiers:
                raise ValueError('Duplicate tool receipt ID')
            identifiers.add(receipt.id)


def historical_branches(graph):
    for branch in graph.get('branches', []):
        pending = branch.pop('workspace_intervention', None)
        if pending:
            branch['historical_workspace_intervention'] = pending
            branch['historical_workspace_status'] = branch.get('status')
            branch['status'] = 'disabled'
    return graph


def export_history(session, project_id, runs, *, include_tool_payloads=False):
    # Only transfer receipts for the captured runs, even if a new run starts mid-export.
    run_ids = {run['id'] for run in runs}
    fields = [getattr(ToolExecution, key) for key in ArchivedToolReceipt.model_fields if key != 'payload_omitted']
    if include_tool_payloads:
        fields.extend((ToolExecution.arguments, ToolExecution.result))
    query = select(*fields).join(TaskRun).where(TaskRun.project_id == project_id)
    receipts = []
    for row in session.execute(query).mappings():
        if row['run_id'] in run_ids:
            receipts.append(dict(row) if include_tool_payloads else dict(row, payload_omitted=True))
    return {'tool_executions':receipts,
            'interventions':[readback(session,row) for row in session.scalars(
                select(Intervention).where(Intervention.project_id==project_id))],
            'action_decisions':[asdict(row) for row in session.scalars(
                select(ActionDecision).where(ActionDecision.project_id==project_id))]}


def history_ids(history):
    return [row['id'] for key in ('action_decisions','tool_executions') for row in history.get(key,[])] + [ident
            for row in history.get('interventions',[]) for ident in [row['id'],*[e['id'] for e in row.get('effects',[])]]]


def historical_resource(resource):
    value=dict(resource or {})
    if value.get('pending_intervention'):
        value['historical_pending_intervention']=value.pop('pending_intervention')
    controls = dict(value.get('historical_execution_control') or {})
    for key in EXECUTION_CONTROL_FIELDS:
        if key in value:
            controls[key] = value.pop(key)
    if controls:
        value['historical_execution_control'] = controls
    return value


def import_history(session, project_id, history, remap):
    # Imported actions/instructions are inspectable historical records. They
    # cannot approve a fresh process, deliver instructions or start an effect.
    session.flush()
    for row in history.get('tool_executions', []):
        # The parent runs are already flushed. Reuse the action ID mapping shared
        # with decisions and delegated nodes, never the live runtime's receipt ID.
        # Arguments and results are historical observations. A file's literal
        # contents may happen to equal an ID and must survive a local copy intact.
        omitted = row.get('payload_omitted', False)
        session.add(ToolExecution(
            id=remap(row['id']), run_id=remap(row['run_id']), tool=row['tool'],
            status='interrupted' if row['status'] in ('running', 'waiting') else row['status'],
            created_at=row['created_at'], updated_at=row['updated_at'], elapsed=row['elapsed'],
            arguments={} if omitted else row['arguments'],
            result={'payload_omitted': True} if omitted else row['result']))
    for original in history.get('interventions',[]):
        fields={key:remap(value) for key,value in original.items() if key in Intervention.__table__.columns.keys()}
        fields.update(project_id=project_id,status='superseded',actor='imported_history',
                      impact={**fields.get('impact',{}),'original_status':original['status'],'original_id':original['id']})
        session.add(Intervention(**fields));session.flush()
        for original_effect in original.get('effects',[]):
            fields={key:remap(value) for key,value in original_effect.items() if key in InterventionEffect.__table__.columns.keys()}
            fields.update(project_id=project_id,status='superseded',target={},lease_owner=None,lease_until=0,
                          observation={**fields.get('observation',{}),'original_status':original_effect['status']})
            session.add(InterventionEffect(**fields))
    for original in history.get('action_decisions',[]):
        fields={key:remap(value) for key,value in original.items() if key in ActionDecision.__table__.columns.keys()}
        fields.update(project_id=project_id,status='stale',answer={**fields.get('answer',{}),
            'original_status':original['status'],'original_id':original['id'],'authority':'historical imported decision'})
        session.add(ActionDecision(**fields))
