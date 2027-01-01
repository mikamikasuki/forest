"""Declared measured trial comparison without discarding editable work."""
import math
from research.validation.comparability import (comparison_declaration, execution_scope_changed,
                                               local_command_run, same_declaration,
                                               unscoped_command_receipt_metric)

def metric_value(metrics,path):
    value=metrics
    for part in path.strip('/').replace('/','.').split('.'):
        value=value[int(part)] if isinstance(value,list) else value[part]
    if isinstance(value,bool) or not isinstance(value,(int,float)):
        raise ValueError('Objective must resolve to a finite measured number')
    if isinstance(value,float) and not math.isfinite(value):
        raise ValueError('Objective must resolve to a finite measured number')
    # Preserve exact integer counts, including values beyond binary64 precision.
    return value

def compare_trials(runs,objective):
    if not objective or not objective.get('metric'):return []
    direction=objective.get('direction','min')
    if direction not in ('min','max'):raise ValueError('Objective direction must be min or max')
    best=[];rows=[]
    for run in sorted(runs,key=lambda r:r.get('created_at','')):
        if run.get('kind') not in ('experiment','command','agent'):continue
        row={'run_id':run['id'],'status':run['status'],'metric':objective['metric'],'value':None,'disposition':'unmeasured'}
        if run['status']!='completed':
            row['disposition']='failed' if run['status'] in ('failed','interrupted') else 'pending';rows.append(row);continue
        metrics=run.get('metrics',{})
        metric=objective['metric']
        scope=metric.strip('/').replace('/','.').split('.')[0]
        # An unqualified historical elapsed or exit-code value could describe
        # either the executor or the command's own measurement. Require scope.
        if unscoped_command_receipt_metric(run,metric):
            rows.append(row);continue
        try:value=metric_value(metrics,metric)
        except (KeyError,ValueError,IndexError,TypeError):
            # Explicit paths must never fall back into a different scope:
            # a user-defined execution_metrics object isn't an executor receipt.
            if local_command_run(run) and scope in ('execution_metrics','observed_metrics'):
                rows.append(row);continue
            try:value=metric_value(metrics.get('observed_metrics',{}),metric)
            except (KeyError,ValueError,IndexError,TypeError):rows.append(row);continue
        declaration=comparison_declaration(run,objective)
        verification=run.get('verification_status','unverified')
        numerical=run.get('numerical_verification',{})
        numerical_ready=isinstance(numerical,dict) and numerical.get('ready') is True
        required=run.get('verification_policy')=='required' or run.get('config',{}).get('verification_policy')=='required' or run.get('kind')=='agent'
        row.update(value=value,conditions=declaration['signature'],comparison_declaration=declaration,
                   comparison_eligible=declaration['complete'] and (not required or (verification=='accepted' and numerical_ready)),
                   verification_status=verification,numerical_verification=numerical,
                   evidence_label='MEASURED' if run.get('kind')!='agent' or numerical_ready else 'REPORTED')
        changed = execution_scope_changed(run)
        evaluation = {} if changed else (run.get('config') or {}).get('evaluation_context') or {}
        classification='adaptive' if evaluation.get('feedback_run_ids') else evaluation.get('classification','exploratory')
        row.update(evaluation_context=evaluation,evaluation_classification=classification,
            held_out_confirmation_eligible=classification=='independent_confirmation',
            independent_held_out_confirmation=classification=='independent_confirmation' and verification=='accepted' and numerical_ready)
        applicability = run.get('goal_applicability')
        if applicability is not None:
            row['goal_applicability'] = applicability
            if not applicability['ready']:
                row.update(comparison_eligible=False, disposition='goal_review_required',
                           comparison_status='goal_review_required', comparator_run_id=None)
                rows.append(row); continue
        if not declaration['complete'] or (required and (verification!='accepted' or not numerical_ready)):
            row.update(disposition='incomparable' if declaration['conflicting_fields'] else 'unverified',
                       comparison_status='incomparable' if declaration['conflicting_fields'] else 'unverified',comparator_run_id=None)
            if not changed and objective.get('exploratory_grouping') is True:
                # An explicit tentative display group does not select a winner.
                row['exploratory_group']={key:value for key,value in declaration['signature'].items() if key!='comparison_fields'}
            rows.append(row);continue
        previous=next((item for item in best if same_declaration(item['conditions'],declaration['signature'])),None)
        improved=previous is None or (value<previous['value'] if direction=='min' else value>previous['value'])
        row.update(disposition='baseline' if previous is None else 'improved' if improved else 'no_improvement',
                   comparison_status='declared' if previous is None else 'directly_comparable',
                   comparator_run_id=previous['run_id'] if previous else None)
        if improved:
            if previous is not None: best.remove(previous)
            best.append(row)
        rows.append(row)
    return rows
