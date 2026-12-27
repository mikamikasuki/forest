"""Structured scientific dependencies and precise stale locations.

Canonical legacy bindings remain supported. Prose mentioning an identifier is
not a dependency, and an unrelated edit does not invalidate every manuscript.
"""
import os

from sqlalchemy import select
from services.api.db import TaskRun, Node, Figure, PaperDocument, ResearchClaim, SourcePaper, Analysis, Branch, Project, now

REFERENCE_KEYS = {
    'run_id': 'run', 'run_ids': 'run', 'source_run_ids': 'run', 'evidence_run_ids': 'run',
    'analysis_run_id': 'run', 'analysis_run_ids': 'run', 'compile_run_id': 'run',
    'source_analysis_id': 'analysis',
    'node_id': 'node', 'source_node_id': 'node', 'producer_node_id': 'node',
    'figure_id': 'figure', 'figure_ids': 'figure', 'claim_id': 'claim', 'claim_ids': 'claim',
    'source_id': 'source', 'source_ids': 'source', 'verification_node_id': 'node',
}


def record_bindings(data):
    bindings=[]
    def visit(value, pointer=''):
        if isinstance(value, list):
            for index,item in enumerate(value): visit(item,pointer+'/'+str(index))
        elif isinstance(value, dict):
            # An explicit binding can locate one paragraph/claim/figure rather
            # than invalidating the whole document without an explanation.
            explicit=value.get('source_kind') in ('run','node','figure','claim','source','analysis','file') and isinstance(value.get('source_id'),str)
            if explicit:
                bindings.append({'source_kind':value['source_kind'],'source_id':value['source_id'],
                    'target_path':value.get('target_path',pointer), 'artifact_path':value.get('artifact_path'),
                    'source_revision':value.get('source_revision'), **{key:value[key] for key in
                    ('metric_pointer','metric_id','source_run_id','passage_id','target_artifact_path') if key in value}})
            if isinstance(value.get('run_id'),str) and isinstance(value.get('path'),str):
                bindings.append({'source_kind':'file','source_id':value['path'],
                    'target_path':value.get('target_path',pointer), 'artifact_path':value['path']})
            for key,item in value.items():
                path=pointer+'/'+str(key).replace('~','~0').replace('/','~1')
                if key in REFERENCE_KEYS and not (explicit and key=='source_id'):
                    ids=item if isinstance(item,list) else [item]
                    for ident in ids:
                        if isinstance(ident,str): bindings.append({'source_kind':REFERENCE_KEYS[key],
                            'source_id':ident,'target_path':value.get('target_path',path),
                            'artifact_path':value.get('artifact_path',value.get('path'))})
                elif key not in ('stale_dependencies','dependency_impact'):
                    visit(item,path)
    visit(data)
    return bindings


def _file_identity(path):
    # Records can hold any accepted spelling of a path, such as './data/a.csv'.
    # A backslash stays a filename character on POSIX.
    return os.path.normcase(os.path.normpath(path))


def invalidate_dependents(session, project_id, origin, *, removed_file_tree=None):
    # Callers serialize scientific record edits with the project writer lock.
    changed_file=_file_identity(origin)
    removed_tree=None if removed_file_tree is None else _file_identity(removed_file_tree)
    aliases={origin}
    aliases.update(session.scalars(select(TaskRun.id).where(TaskRun.project_id==project_id,TaskRun.node_id==origin)))
    records=[obj for cls in (Figure,PaperDocument,ResearchClaim,Analysis)
             for obj in session.scalars(select(cls).where(cls.project_id==project_id))]
    def matches(binding):
        source_id = binding['source_id']
        if source_id in aliases:
            return True
        if binding['source_kind'] != 'file':
            return False
        path = _file_identity(source_id)
        if path == changed_file:
            return True
        # Match the directory even when cleanup is retrying after disk removal.
        return removed_tree is not None and (path == removed_tree or path.startswith(removed_tree + os.sep))

    impacts=[]; changed=set()
    while True:
        discovered=False
        for record in records:
            bindings=[binding for binding in record_bindings(record.data) if matches(binding)]
            if not bindings or record.id in changed: continue
            changed.add(record.id);aliases.add(record.id);discovered=True
            recorded=[{**binding,'changed_origin':origin,'observed_at':now()} for binding in bindings]
            previous=record.data.get('stale_dependencies',[])
            by_key={(item.get('source_id'),item.get('target_path')):item for item in previous if isinstance(item,dict)}
            by_key.update({(item['source_id'],item['target_path']):item for item in recorded})
            record.status='needs_update'
            record.data={**record.data,'stale_reason':'Bound upstream material changed: '+origin,
                         'stale_dependencies':list(by_key.values())}
            impacts.append({'record_id':record.id,'locations':recorded})
        if not discovered: break
    branches={branch.id: branch.workspace for branch in session.scalars(
        select(Branch).where(Branch.project_id==project_id))}
    def node_ref_paths(node, ref):
        if isinstance(ref, str):
            ref={'path': ref}
        if not isinstance(ref, dict):
            return ()
        path=ref.get('path')
        if not isinstance(path, str) or not path:
            return ()
        if ref.get('project_scope'):
            return (_file_identity(path),)
        # A declared node-produced input resolves to the producer's saved run
        # file when it exists, not to the branch working copy.
        if ref.get('node_id'):
            return ()
        workspace=branches.get(ref.get('branch_id') or node.branch_id)
        if workspace is None:
            return ()
        return (_file_identity(os.path.join(workspace, path)),)
    def file_changed(path):
        return path==changed_file or (removed_tree is not None and (
            path==removed_tree or path.startswith(removed_tree + os.sep)))

    matched=set()
    runs=set()
    for node in session.scalars(select(Node).where(Node.project_id==project_id)):
        if any(file_changed(path) for ref in (node.inputs or []) for path in node_ref_paths(node, ref)):
            matched.add(node.id)
        for key in ('last_run_id','latest_run_id'):
            run_id=(node.extra or {}).get(key)
            if isinstance(run_id,str):
                runs.add((node.id,run_id))

    # Use the worker's actual bindings, not every mapping on the branch:
    # a local file shadows a reference and explicit inputs are staged last.
    # Check both the promoted result and a possible replacement in flight.
    if runs:
        bindings=select(TaskRun.id,TaskRun.node_id,TaskRun.config['resolved_branch_references'],
                        TaskRun.config['resolved_inputs']).where(
            TaskRun.project_id==project_id,TaskRun.id.in_([rid for _,rid in runs]))
        for run_id,node_id,inherited,explicit in session.execute(bindings):
            if not inherited or (node_id,run_id) not in runs:
                continue
            sources={_file_identity(ref['destination']): ref['source_path'] for ref in inherited}
            for ref in explicit or []:
                sources.pop(_file_identity(ref['destination']),None)
            if any(file_changed(_file_identity(path)) for path in sources.values()):
                matched.add(node_id)
    if matched:
        from research.kernel.graph import ImpactAnalyzer
        from services.api.common import graph_from_db
        project=session.get(Project,project_id)
        graph=graph_from_db(session,project)
        impact=ImpactAnalyzer(graph).resolve([{
            'id': node_id, 'category': 'semantic',
            'reason': 'Input file changed: ' + origin,
        } for node_id in matched])
        rerun_nodes=set(impact['rerun_nodes'])
        refresh_nodes=set(impact['refresh_nodes'])
        for node_id in rerun_nodes | refresh_nodes:
            node=session.get(Node,node_id)
            if node is None:
                continue
            extra=dict(node.extra or {})
            extra['context_stale']=True
            if node.outputs:
                node.deliverable_status='needs_update'
                extra['results_current']=False
            extra['needs_rerun']=node_id in rerun_nodes
            extra['rerun_generation']=int(extra.get('rerun_generation',0))+1
            node.extra=extra
    return impacts


def validate_bindings(session,project_id,data):
    """Return `data` with each file binding named by its project-relative path."""
    from services.api.common import error,project_dir,safe_path
    models={'run':TaskRun,'node':Node,'figure':Figure,'claim':ResearchClaim,'source':SourcePaper,'analysis':Analysis}
    def visit(value):
        if isinstance(value,list): return [visit(item) for item in value]
        if isinstance(value,dict):
            file_source={}
            if 'dependency_bindings' in value:
                entries=value['dependency_bindings']
                if not isinstance(entries,list) or any(not isinstance(item,dict) or not {'source_kind','source_id','target_path'}<=item.keys() for item in entries):
                    error('INVALID_DEPENDENCY','dependency_bindings must contain structured sources and target paths',422)
            if 'source_kind' in value:
                kind=value['source_kind'];ident=value.get('source_id');pointer=value.get('target_path')
                if kind not in (*models,'file') or not isinstance(ident,str) or not ident or (pointer is not None and (not isinstance(pointer,str) or pointer and not pointer.startswith('/'))):
                    error('INVALID_DEPENDENCY','Dependency source and JSON target path are invalid',422)
                if kind=='file':
                    root=project_dir(project_id)
                    file_source={'source_id':safe_path(root,ident).relative_to(root.resolve()).as_posix()}
                else:
                    record=session.get(models[kind],ident)
                    if not record or record.project_id!=project_id:
                        error('INVALID_DEPENDENCY','Bound source must exist in this project',422)
                if value.get('target_artifact_path'): safe_path(project_dir(project_id),value['target_artifact_path'])
            return {key:item if key in ('stale_dependencies','dependency_impact') else visit(item)
                    for key,item in value.items()} | file_source
        return value
    return visit(data)
