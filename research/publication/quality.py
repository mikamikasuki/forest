"""Inspect full-submission evidence; absent measurements never become passes.

This is a delivery/coverage audit. Scientific merit remains the independent
reviewer's evidenced judgment and no machine audit predicts venue acceptance.
"""
from __future__ import annotations

import csv
import json
import math
from pathlib import Path
import re
from statistics import median
from urllib.parse import urlparse

from research.validation.metrics import pointer_array_index

from .profile import publication_profile


def _path(root, relative):
    root = Path(root).resolve()
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
        raise ValueError('Use a nonempty relative evidence path')
    value = (root / relative).resolve()
    if not value.is_relative_to(root):
        raise ValueError('Evidence path leaves its project/workspace')
    return value


def _load(path):
    return json.loads(path.read_text(encoding='utf-8'))


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _pointer(value,path):
    for key in path.strip('/').split('/'):
        if isinstance(value, list):
            value = value[pointer_array_index(key)]
        else:
            value = value[key.replace('~1', '/').replace('~0', '~')]
    return value


def _analysis_values(run, pointers):
    actual=run.get('metrics',{}).get('observed_metrics',run.get('metrics',{}))
    values={}
    for key in ('effect','ci_low','ci_high'):
        # Source values must already be actual finite numbers: a boolean flag or
        # numeric-looking string is not a measured effect or interval endpoint.
        value=_pointer(actual,pointers[key])
        if not _number(value):
            raise ValueError('Analysis metric must be an actual finite number, not a boolean or numeric string')
        values[key]=float(value)
    return values


def _official(url, kind):
    """Require a final proceedings record, or a sourced official decision."""
    parsed = urlparse(url or '')
    if parsed.scheme != 'https':
        return False
    host = (parsed.hostname or '').lower()
    if kind == 'official_decision':
        return host == 'openreview.net' and parsed.path == '/forum' and bool(parsed.query)
    if kind != 'official_proceedings':
        return False
    if host in {'roboticsproceedings.org', 'www.roboticsproceedings.org'}:
        # RSS uses a volume and paper-number landing record, e.g. DROID's
        # /rss20/p120.html. A proceedings index or direct PDF is not that record.
        # URL eligibility does not replace the importer's actual page/title
        # checks or this audit's full-text, passage and peer-analysis evidence.
        return (parsed.netloc.lower() in {host, host + ':443'} and not parsed.params
                and re.fullmatch(r'/rss(?:0[1-9]|[1-9][0-9])/p(?!000)[0-9]{3}\.html', parsed.path) is not None)
    paths = {'proceedings.mlr.press': '.html', 'papers.nips.cc': '/paper',
             'proceedings.neurips.cc': '/paper', 'openaccess.thecvf.com': '.html',
             'proceedings.iclr.cc': '/paper_files/paper/',
             'aclanthology.org': '/', 'dl.acm.org': '/doi/',
             'ieeexplore.ieee.org': '/document/', 'nature.com': '/articles/',
             'www.nature.com': '/articles/', 'science.org': '/doi/', 'www.science.org': '/doi/'}
    marker = paths.get(host)
    return bool(marker and marker in parsed.path and parsed.path.strip('/'))


_ACCEPTED = re.compile(r'\baccept(?:ed)?\b')
# Words that, ahead of "accept", make it a refusal, a possibility or a reviewer's rating.
_NOT_A_DECISION = re.compile(
    r"\b(?:not|never|neither|nor|no|non|cannot|unable|fail(?:s|ed)?|declined?|denied|"
    r"may|might|can|could|would|should|will|whether|"
    r"weak|borderline|rating|score|recommend(?:s|ed|ation)?)\b|n['’]t\b")
_CONDITIONAL = re.compile(r'\b(?:if|unless|until|conditional(?:ly)?|provisional(?:ly)?|provided|pending|subject to|withdrawn)\b')


def _accepted_decision(text):
    """Require a plain acceptance; negated, conditional or unclear text stays unverified."""
    text = text.lower()
    if 'reject' in text:
        return False
    # A whole OpenReview page also holds reviews, so its labelled decision decides.
    labelled = re.findall(r'\bdecision\s*:\s*([^.;!?]*)', text)
    clauses = [re.split(r'\b\w+\s*:', value)[0] for value in labelled] or [
        clause for clause in re.split(r'[.;!?]|\n\s*\n', text) if _ACCEPTED.search(clause)]
    return bool(clauses) and all(
        (match := _ACCEPTED.search(clause)) is not None
        and not _NOT_A_DECISION.search(clause[:match.start()])
        and not re.match(r'\s*[:=]?\s*(?:no|not|false)\b', clause[match.end():])
        and not _CONDITIONAL.search(clause)
        for clause in clauses)


def _rows(path):
    if path.suffix.lower() == '.csv':
        with path.open(encoding='utf-8', newline='') as stream:
            return list(csv.DictReader(stream))
    if path.suffix.lower() == '.json':
        value = _load(path)
        rows = value if isinstance(value, list) else value.get('observations', value.get('rows'))
        if isinstance(rows, list) and all(isinstance(x, dict) for x in rows):
            return rows
    raise ValueError('Raw observations must be a CSV or a JSON array/rows/observations')


def _main_extent(pages):
    """Count actual main-text pages/words before the reference/appendix header."""
    words, count = 0, 0
    for text in pages:
        boundary=re.search(r'(?:^|\n)\s*(?:References|Bibliography|Appendix|Appendices)\s*(?:\n|$)',text,re.I)
        main=text[:boundary.start()] if boundary else text
        tokens=re.findall(r'\b[\w]+(?:[-’\'][\w]+)*\b',main)
        words+=len(tokens)
        if tokens:count+=1
        if boundary:break
    return {'main_pages':count,'main_words':words}


def _source_extent(source):
    grouped={}
    for passage in source.get('passages',[]):
        page=passage.get('page')
        if isinstance(page,int) and not isinstance(page,bool) and page>0:
            grouped.setdefault(page,[]).append(passage.get('text',''))
    return _main_extent(['\n'.join(grouped[page]) for page in sorted(grouped)])


_DOI_EMBEDDED = re.compile(
    r'(?:https?://(?:www\.)?(?:dx\.)?doi\.org/|doi:)\s*(10\.\d{4,9}/[^\s?#]+)', re.I)
_DOI_BARE = re.compile(r'(10\.\d{4,9}/[^\s?#]+)', re.I)
_ARXIV_ID = r'(?:[a-z][a-z-]*(?:\.[a-z]{2})?/\d{7}|\d{4}\.\d{4,5})'
_ARXIV_URL = re.compile(
    rf'https?://(?:www\.)?(?:export\.)?arxiv\.org/(?:abs|pdf|html)/({_ARXIV_ID})(v\d+)?(?:\.pdf)?', re.I)
_ARXIV_DOI = re.compile(rf'10\.48550/arxiv\.({_ARXIV_ID})(v\d+)?', re.I)
_ARXIV_BARE = re.compile(rf'(?:arxiv:)?({_ARXIV_ID})(v\d+)?(?:\.pdf)?', re.I)


def _clean_doi(value):
    text = value.strip().lower()
    while text.endswith(('.', '/')):
        text = text[:-1]
    return text


def _dois(value):
    if not isinstance(value, str):
        return []
    text = value.strip()
    if not text:
        return []
    found = [_clean_doi(match.group(1)) for match in _DOI_EMBEDDED.finditer(text)]
    if not found:
        bare = _DOI_BARE.fullmatch(text)
        if bare:
            found.append(_clean_doi(bare.group(1)))
    return [doi for doi in found if doi.startswith('10.')]


def _arxiv_ids(value):
    if not isinstance(value, str):
        return []
    text = value.strip()
    if not text:
        return []
    found = [match.group(1).lower() for match in _ARXIV_URL.finditer(text)]
    found.extend(match.group(1).lower() for match in _ARXIV_DOI.finditer(text))
    bare = _ARXIV_BARE.fullmatch(text)
    if bare:
        found.append(bare.group(1).lower())
    return found


def _record_url(value):
    """Normalize one http(s) record URL. A site root or empty URL is not an identity."""
    if not isinstance(value, str):
        return None
    try:
        parsed = urlparse(value.strip())
        scheme = (parsed.scheme or '').lower()
        host = (parsed.hostname or '').lower()
        port = parsed.port
    except ValueError:
        # A malformed stored URL is not an identity; it must not break the audit.
        return None
    if scheme not in ('http', 'https'):
        return None
    if host.startswith('www.'):
        host = host[4:]
    if not host:
        return None
    if port and not ((scheme == 'http' and port == 80) or (scheme == 'https' and port == 443)):
        host = host + ':' + str(port)
    path = parsed.path or ''
    if path != '/' and path.endswith('/'):
        path = path.rstrip('/')
    if path == '/':
        path = ''
    query = parsed.query
    if not path and not query:
        return None
    return 'https://' + host + path + (('?' + query) if query else '')


def _publication_keys(source, peer):
    """DOI, arXiv, and record-URL keys from source data and the peer. Title is not a key."""
    values = []
    if isinstance(source, dict):
        values.extend(source.get(name) for name in ('doi', 'arxiv_id', 'url', 'acceptance_url', 'proceedings_url'))
    if isinstance(peer, dict):
        values.append(peer.get('acceptance_url'))
    keys = set()
    for value in values:
        for doi in _dois(value):
            keys.add(('doi', doi))
        for arxiv in _arxiv_ids(value):
            keys.add(('arxiv', arxiv))
        url = _record_url(value)
        if url:
            keys.add(('url', url))
    return keys


def _publication_groups(usable):
    """Usable records that share any identity key are one paper, including transitive chains."""
    parent = list(range(len(usable)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left, right):
        left, right = find(left), find(right)
        if left != right:
            parent[right] = left

    owners = {}
    for index, (sid, _peer, _extent, keys) in enumerate(usable):
        for key in keys or {('source', sid)}:
            prior = owners.get(key)
            if prior is None:
                owners[key] = index
            else:
                union(prior, index)
    groups = {}
    for index in range(len(usable)):
        groups.setdefault(find(index), []).append(index)
    return [groups[root] for root in sorted(groups, key=lambda root: groups[root][0])]


def assess_submission(root, profile=None, *, sources=(), runs=(), manifest=None):
    """Cross-check editable manifests against actual source, run and file evidence."""
    root = Path(root)
    profile = profile or publication_profile()
    if profile['id'] == 'operational':
        return {'status': 'not_requested', 'ready': True, 'profile': profile, 'gaps': []}
    gaps = []
    def gap(code, finding, role):
        gaps.append({'code': code, 'finding': finding, 'next_role': role})
    run_by_id = {r['id']: r for r in runs}
    source_by_id = {s['id']: s for s in sources}
    manifest_path = None
    if manifest is None:
        candidates = [root / profile['evidence_manifest']]
        candidates.extend(root / r.get('output_path', '') / 'workspace' / profile['evidence_manifest']
                          for r in runs if r.get('status') == 'completed')
        for path in candidates:
            try:
                if not path.resolve().is_relative_to(root.resolve()) or not path.is_file():
                    continue
                manifest = _load(path)
                manifest_path = str(path.relative_to(root))
                break
            except (OSError, ValueError, TypeError):
                gap('invalid_manifest', 'The saved submission manifest is unreadable: ' + str(path), 'Experiment Designer')
    if not isinstance(manifest, dict):
        gap('missing_manifest', 'Create an evidence-backed ' + profile['evidence_manifest'] + ' for the full submission.', 'Experiment Designer')
        return {'status': 'needs_revision', 'ready': False, 'profile': profile, 'gaps': gaps, 'counts': {}}
    def array(name):
        value=manifest.get(name,[])
        if not isinstance(value,list):
            gap('invalid_'+name,name+' must be an array of actual evidence records.','Experiment Designer')
            return []
        return value
    for key in ('target_venue', 'central_claim', 'candidate'):
        if not isinstance(manifest.get(key), str) or not manifest[key].strip():
            gap('missing_' + key, 'State the concrete ' + key + ' in the editable submission protocol.', 'Experiment Designer')

    peers = []
    peer_extents=[]
    seen = set()
    usable = []
    for peer in array('comparable_papers'):
        if not isinstance(peer, dict):
            gap('invalid_peer', 'Comparable-paper analyses must be objects.', 'Benchmark Curator'); continue
        sid = peer.get('source_id')
        source = source_by_id.get(sid, {}).get('data', {})
        passages = {p.get('id'): p for p in source.get('passages', []) if isinstance(p, dict)}
        scope=source.get('read_scope',source.get('reading_scope'))
        valid = sid not in seen and scope in ('full_text','fulltext') and bool(passages)
        valid = valid and _official(peer.get('acceptance_url'), peer.get('acceptance_kind'))
        # The final URL must actually occur in the imported source provenance.
        source_urls = {source.get('url'), source.get('acceptance_url'), source.get('proceedings_url')}
        source_urls.update(p.get('source_url') for p in passages.values())
        valid = valid and peer.get('acceptance_url') in source_urls
        if peer.get('acceptance_kind') == 'official_decision':
            decision = passages.get(peer.get('acceptance_passage_id'), {}).get('text', '')
            valid = valid and _accepted_decision(decision)
        for field in ('relevance', 'experiment_design', 'figures', 'tables', 'adopted_changes'):
            detail = peer.get(field)
            valid = valid and isinstance(detail, dict) and bool(detail.get('finding')) and isinstance(detail.get('passage_ids'),list) and bool(detail.get('passage_ids'))
            if isinstance(detail, dict):
                valid = valid and all(ref in passages for ref in detail.get('passage_ids', []))
        scale = peer.get('scale', {})
        unknowns=peer.get('scale_unknowns',{})
        valid=valid and isinstance(scale,dict) and isinstance(unknowns,dict)
        if isinstance(scale,dict) and isinstance(unknowns,dict):
            for dimension in ('datasets','baselines','seeds','independent_units'):
                value=scale.get(dimension)
                if dimension not in scale:
                    valid=False
                elif value is None:
                    note=unknowns.get(dimension)
                    if isinstance(note,str):
                        valid=valid and bool(note.strip()) and bool(peer.get('experiment_design',{}).get('passage_ids'))
                    else:
                        valid=valid and isinstance(note,dict) and bool(note.get('reason')) and bool(note.get('passage_ids')) and all(p in passages for p in note.get('passage_ids',[]))
                else:
                    valid=valid and _number(value) and value>0
        if valid:
            extent=_source_extent(source)
            if not extent['main_words'] or not extent['main_pages']:
                gap('missing_peer_extent','Read page-indexed full text to derive actual manuscript length for '+str(sid)+'.','Benchmark Curator')
                continue
            seen.add(sid)
            usable.append((sid, peer, extent, _publication_keys(source, peer)))
        else:
            gap('unverified_peer', 'Read full text and official acceptance evidence, and source each design/visual/scale finding for ' + str(sid) + '.', 'Benchmark Curator')
    for group in _publication_groups(usable):
        sid, peer, extent, _keys = usable[group[0]]
        peers.append(peer)
        peer_extents.append(extent)
        if len(group) > 1:
            aliases = ', '.join(str(usable[index][0]) for index in group[1:])
            gap('duplicate_peer_alias', aliases + ' duplicate comparable paper ' + str(sid) + '; aliases of one publication count once.', 'Benchmark Curator')
    if len(peers) < profile['accepted_papers']:
        gap('accepted_corpus', f"Only {len(peers)} usable accepted-paper analyses; require {profile['accepted_papers']} closely related accepted papers.", 'Literature Scout')
    compatible_values={k:[p['scale'][k] for p in peers if _number(p['scale'].get(k)) and p.get('scale_comparability',{}).get(k) is True]
                       for k in ('datasets','baselines','seeds')}
    targets = {k:max(profile[k],math.ceil(median(values))) if len(values)>=3 else profile[k]
               for k,values in compatible_values.items()}
    actual_unit=manifest.get('statistical_unit')
    unit_values=[p['scale']['independent_units'] for p in peers if _number(p['scale'].get('independent_units')) and
                 actual_unit and p['scale'].get('unit_type')==actual_unit and p.get('scale_comparability',{}).get('independent_units') is True]
    unit_target=math.ceil(median(unit_values)) if len(unit_values)>=3 else None
    length_targets={key:math.ceil(median([p[key] for p in peer_extents])) for key in ('main_pages','main_words')} if peer_extents else {}

    def records(name, fields):
        rows = manifest.get(name, [])
        if not isinstance(rows, list):
            gap('invalid_' + name, name + ' must be a list of concrete designs.', 'Experiment Designer'); return []
        valid = []
        ids = set()
        for row in rows:
            if not isinstance(row, dict) or any(not row.get(k) for k in fields) or row.get('id') in ids:
                gap('invalid_' + name, 'Supply distinct ' + name + ' with ' + ', '.join(fields) + '.', 'Experiment Designer')
                continue
            ids.add(row['id']); valid.append(row)
        return valid
    datasets = records('datasets', ('id', 'source', 'split_policy', 'sample_size'))
    baselines = records('baselines', ('id', 'source', 'fair_budget'))
    ablations = records('ablations', ('id', 'mechanism'))
    studies = records('studies', ('id', 'argumentative_duty'))
    candidate_id = manifest.get('candidate')
    candidate_id = candidate_id if isinstance(candidate_id, str) and candidate_id.strip() else None
    if candidate_id is not None and any(x['id'] == candidate_id for x in baselines):
        gap('invalid_baselines', 'Declare comparator IDs distinct from the candidate ' + candidate_id + '.', 'Experiment Designer')
        baselines = [x for x in baselines if x['id'] != candidate_id]
    comparator_ids = {x['id'] for x in baselines}
    if candidate_id is not None:
        comparator_ids.add(candidate_id)
    colliding_ablations = [x['id'] for x in ablations if x['id'] in comparator_ids]
    if colliding_ablations:
        gap('invalid_ablations', 'Give mechanism ablations IDs distinct from the candidate and baselines: ' + ', '.join(sorted(map(str, colliding_ablations))) + '.', 'Experiment Designer')
        ablations = [x for x in ablations if x['id'] not in comparator_ids]
    seeds = manifest.get('seeds', [])
    if not isinstance(seeds, list) or any(isinstance(s, bool) or not isinstance(s, int) for s in seeds) or len(set(seeds)) != len(seeds):
        gap('invalid_seeds', 'Declare distinct integer seeds/independent replicate IDs.', 'Experiment Designer'); seeds = []
    for name, observed in (('datasets', len(datasets)), ('baselines', len(baselines)), ('seeds', len(seeds))):
        if observed < targets[name]:
            gap('scale_' + name, f"Planned {name}: {observed}; accepted-paper-informed target: {targets[name]}.", 'Experiment Designer')
    if len(ablations) < profile['ablations']:
        gap('scale_ablations', f"Require {profile['ablations']} distinct mechanism ablations.", 'Experiment Designer')
    duties = {x['argumentative_duty'] for x in studies}
    missing_duties = set(profile['experiment_duties']) - duties
    if missing_duties:
        gap('study_coverage', 'Design studies for ' + ', '.join(sorted(missing_duties)) + '.', 'Experiment Designer')
    for study in studies:
        if study['argumentative_duty'] not in profile['experiment_duties']:
            gap('invalid_duty', 'Assign a concrete scientific duty to ' + study['id'] + '.', 'Experiment Designer')

    receipts = {}
    def completed(rid):
        if rid in receipts:
            return receipts[rid]
        run = run_by_id.get(rid, {})
        ok = run.get('status') == 'completed'
        try:
            receipt = _load(_path(root, run.get('output_path', '') + '/result.json'))
            expected = run.get('config', {}).get('execution_attempt', {}).get('id')
            ok = ok and receipt.get('status') == 'completed' and (not expected or receipt.get('attempt_id') == expected)
        except (OSError, ValueError, TypeError):
            ok = False
        receipts[rid] = bool(ok)
        return receipts[rid]
    observed = set()
    measured_runs = set()
    units = {}
    raw_cache = {}
    declared_metrics = set()
    for container in (manifest, *[x for x in manifest.get('datasets', []) if isinstance(x, dict)],
                      *[x for x in manifest.get('studies', []) if isinstance(x, dict)]):
        for name in ('outcome_metrics', 'outcome_metric', 'primary_metric', 'primary_outcome',
                     'metric', 'metric_name', 'outcome'):
            value = container.get(name)
            values = [value] if isinstance(value, str) else list(value) if isinstance(value, (list, tuple)) else list(value) if isinstance(value, dict) else []
            declared_metrics.update(item.strip().lower() for item in values
                                    if isinstance(item, str) and item.strip())
    def _outcome_field(name):
        normalized = re.sub(r'[^a-z0-9]+', '_', str(name).lower()).strip('_')
        if declared_metrics:
            return normalized in {re.sub(r'[^a-z0-9]+', '_', item).strip('_') for item in declared_metrics}
        metadata = {'artifact_size', 'file_size', 'size_bytes', 'bytes', 'memory', 'bytes_used',
                    'duration', 'elapsed', 'runtime', 'timestamp', 'wall_time', 'token_count',
                    'num_tokens', 'prompt_tokens', 'completion_tokens', 'n_bytes', 'byte_count', 'filesize'}
        if normalized in metadata or normalized.startswith('artifact_') or normalized.endswith(('_bytes', '_size')):
            return False
        hints = ('score', 'accuracy', 'acc', 'error', 'loss', 'effect', 'measure', 'metric',
                 'auc', 'f1', 'precision', 'recall', 'reward', 'success', 'rate', 'latency',
                 'throughput', 'cost', 'value', 'result', 'outcome', 'performance', 'perplexity',
                 'bleu', 'rouge', 'return', 'gain', 'improvement', 'time', 'quality', 'mse',
                 'mae', 'rmse', 'correlation', 'iou', 'dice', 'target', 'prediction')
        return normalized in {'y'} or any(hint in normalized for hint in hints)
    for cell in array('measured_cells'):
        try:
            rid = cell['run_id']; run = run_by_id.get(rid, {})
            key = (cell['dataset'], cell['method'], cell['seed'], cell['study'])
            if not completed(rid) or run.get('kind') not in ('experiment', 'command', 'agent'):
                raise ValueError('No completed measured execution receipt')
            if run.get('kind') == 'agent' and not any(x.get('status') == 'completed' and x.get('exit_code') == 0 for x in run.get('metrics', {}).get('executions', [])):
                raise ValueError('No successful actual computation in the agent receipt')
            raw = _path(_path(root, run['output_path'] + '/workspace'), cell['raw_path'])
            if raw not in raw_cache:
                raw_cache[raw] = _rows(raw)
            matching = [row for row in raw_cache[raw] if all(str(row.get(name)) == str(value) for name, value in zip(('dataset', 'method', 'seed', 'study'), key))]
            identity = {
                str(raw_id)
                for row in matching
                if (raw_id := row.get('unit_id', row.get('sample_id'))) is not None
                and str(raw_id).strip()
            }
            if not matching or len(identity) != len(matching):
                raise ValueError('Missing/duplicate independent observation identities for this measured cell')
            numeric_fields = [name for name in matching[0] if name not in ('dataset', 'method', 'seed', 'study', 'unit_id', 'sample_id')]
            numeric = False
            for name in numeric_fields:
                if not _outcome_field(name):
                    continue
                try:
                    # CSV observations are strings, but JSON booleans are flags, not measurements.
                    numeric = numeric or all(not isinstance(row[name], bool) and math.isfinite(float(row[name]))
                                             for row in matching)
                except (TypeError, ValueError, KeyError):
                    continue
            if not numeric:
                raise ValueError('No finite numeric declared outcome observations')
            observed.add(key); measured_runs.add(rid)
            units[key] = len(identity)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            gap('unmeasured_cell', str(exc) + ': ' + str(cell), 'Experimenter')
    methods = {x['id'] for x in baselines} | {manifest.get('candidate')}
    expected_cells=set()
    dataset_ids={d['id'] for d in datasets}
    for study in studies:
        if study['argumentative_duty']=='effectiveness':
            # The primary comparison covers all declared benchmarks/baselines.
            expected_cells|={(d,method,seed,study['id']) for d in dataset_ids for method in methods for seed in seeds}
            continue
        scope=study.get('datasets')
        selected_methods=study.get('methods')
        selected_seeds=study.get('seeds',seeds)
        if not isinstance(scope,list) or not scope or any(not isinstance(x,str) for x in scope) or not set(scope)<=dataset_ids or not study.get('scope_rationale'):
            gap('study_scope','Declare relevant datasets and a scientific scope_rationale for '+study['id']+'; do not multiply unrelated ablations across every benchmark.','Experiment Designer')
            continue
        if not isinstance(selected_methods,list) or not selected_methods or any(not isinstance(x,str) for x in selected_methods) or not set(selected_methods)<=(methods|{a['id'] for a in ablations}):
            gap('study_methods','Declare actual comparator/component method IDs for scoped study '+study['id']+'.','Experiment Designer')
            continue
        if not isinstance(selected_seeds,list) or not selected_seeds or any(isinstance(x,bool) or not isinstance(x,int) for x in selected_seeds) or not set(selected_seeds)<=set(seeds):
            gap('study_seeds','Declare independent replicate IDs from the full protocol for '+study['id']+'.','Experiment Designer')
            continue
        expected_cells|={(d,method,seed,study['id']) for d in scope for method in selected_methods for seed in selected_seeds}
    for ablation in ablations:
        if not any(cell[1]==ablation['id'] for cell in expected_cells):
            gap('unplanned_ablation','Assign mechanism ablation '+ablation['id']+' to its relevant scoped experiment.','Experiment Designer')
    missing_cells = expected_cells - observed
    if not expected_cells or missing_cells:
        gap('incomplete_matrix', f"{len(missing_cells)} of {len(expected_cells)} required baseline/candidate/ablation cells remain unmeasured.", 'Experimenter')
    for study in studies:
        if not any(k[3] == study['id'] for k in observed):
            gap('unexecuted_study', 'No measured evidence for study ' + study['id'] + '.', 'Experimenter')
    sizes = {d['id']: d['sample_size'] for d in datasets}
    undersized = [key for key, count in units.items() if not _number(sizes.get(key[0])) or count < max(sizes.get(key[0], 0), unit_target or 1)]
    if undersized:
        gap('insufficient_real_data', f"{len(undersized)} measured cells have fewer independent units than their dataset protocol/accepted-paper target ({unit_target}).", 'Experimenter')

    analysis_ids = array('analysis_run_ids')
    analysis_valid = not (any(
        not isinstance(rid, str) or not completed(rid) or rid in measured_runs
        or run_by_id[rid].get('kind') not in ('analysis', 'agent', 'command')
        for rid in analysis_ids
    ) or len(set(analysis_ids)) < 2)
    if not analysis_valid:
        gap('independent_analysis', 'List at least two distinct completed analysis runs.', 'Analyst')
    assessments={}
    for item in array('analysis_assessments'):
        scope=item.get('scope') if isinstance(item,dict) else None
        pair=(item.get('analysis_run_id'),item.get('secondary_analysis_run_id')) if isinstance(item,dict) else None
        relation=item.get('relation') if isinstance(item,dict) else None
        if (not pair or not all(isinstance(x,str) and x for x in pair)
                or relation not in ('agreement','disagreement','distinct_scope')
                or not isinstance(scope,str) or not scope.strip()):
            gap('invalid_analysis_assessments','Each analysis assessment names two run IDs, relation (agreement, disagreement or distinct_scope) and its scope.','Analyst')
            continue
        assessments[pair]=(relation,scope.strip())
    stats = array('statistics')
    if not stats or any(not isinstance(s, dict) or s.get('analysis_run_id') not in analysis_ids or
                        not all(_number(s.get(k)) for k in ('effect', 'ci_low', 'ci_high')) or s['ci_low'] > s['ci_high'] for s in stats):
        gap('statistics', 'Record actual independently recomputed effects and uncertainty intervals with their analysis run IDs.', 'Analyst')
    default_pointers={'effect':'/improvement','ci_low':'/ci_low','ci_high':'/ci_high'}
    for statistic in stats:
        try:
            if not isinstance(statistic,dict):
                raise TypeError('Statistic must be an object')
            selected=statistic['analysis_run_id']
            pointers=statistic.get('pointers',default_pointers)
            if not isinstance(pointers,dict) or not all(k in pointers for k in ('effect','ci_low','ci_high')):
                raise ValueError('Pointers must name effect, ci_low and ci_high')
            selected_values=_analysis_values(run_by_id[selected],pointers)
            for key in ('effect','ci_low','ci_high'):
                if not math.isclose(selected_values[key],statistic[key],rel_tol=1e-10,abs_tol=1e-12):
                    raise ValueError('Declared statistics do not match the completed analysis measurements')
        except (ValueError,TypeError,KeyError,IndexError) as exc:
            gap('unbound_statistics',str(exc)+': '+str(statistic),'Analyst')
            continue
        if not analysis_valid:
            continue
        agreements,conflicts,unverified,separate=[],[],[],[]
        for rid in dict.fromkeys(analysis_ids):
            if rid==selected:
                continue
            assessment=assessments.get((selected,rid))
            if assessment and assessment[0]=='distinct_scope':
                separate.append(f"{rid} ({assessment[1]})")
                continue
            try:
                other=_analysis_values(run_by_id[rid],pointers)
            except (ValueError,TypeError,KeyError,IndexError):
                unverified.append(rid)
                continue
            if assessment and assessment[0]=='disagreement':
                conflicts.append((rid,other,assessment[1]))
            elif all(math.isclose(other[key],selected_values[key],rel_tol=1e-10,abs_tol=1e-12) for key in ('effect','ci_low','ci_high')):
                agreements.append(rid)
            else:
                conflicts.append((rid,other,assessment[1] if assessment else ''))
        if conflicts:
            detail='; '.join(
                f"{rid} reports effect={values['effect']} CI=[{values['ci_low']}, {values['ci_high']}]"
                + (f" ({assessment})" if assessment else '')
                for rid,values,assessment in conflicts)
            gap('statistics', f"Secondary analysis contradicts the primary statistic on run {selected}: {detail}.", 'Analyst')
        if not agreements:
            if conflicts:
                reason='contradictory secondary analysis run(s): '+', '.join(rid for rid,_,_ in conflicts)
            elif unverified:
                reason='different quantity or unrelated secondary run(s) without matching metric pointers: '+', '.join(unverified)
            elif separate:
                reason='intentional separate scope declared: '+'; '.join(separate)
            else:
                reason='no distinct secondary analysis run was listed'
            gap('independent_analysis', f"Primary statistic on run {selected} lacks source-bound independent recomputation evidence ({reason}).", 'Analyst')
    reviewers = array('reviewer_run_ids')
    if not reviewers or any(not isinstance(rid,str) or not completed(rid) or rid in measured_runs or rid in analysis_ids or run_by_id.get(rid,{}).get('config',{}).get('role') not in ('Reviewer','Submission Reviewer') for rid in reviewers):
        gap('independent_review', 'Complete an independent submission review after measurements, analyses and the compiled draft exist.', 'Submission Reviewer')
    review_records=[]
    for rid in reviewers:
        try:
            review_path=_path(root, run_by_id[rid]['output_path'] + '/workspace/submission_review.json')
            review = _load(review_path)
            if review.get('verdict') != 'ready' or review.get('unresolved_issues') != [] or not review.get('evidence'):
                raise ValueError('Review has unresolved or unevidenced delivery judgments')
            for locator in review['evidence']:
                if isinstance(locator,str):
                    if not _path(root,locator).is_file():raise ValueError('Review refers to an unavailable artifact')
                elif isinstance(locator,dict):
                    source=source_by_id.get(locator.get('source_id'),{}).get('data',{})
                    if not any(p.get('id')==locator.get('passage_id') for p in source.get('passages',[])):
                        raise ValueError('Review refers to an unavailable original source passage')
                else:
                    raise ValueError('Review evidence must name real project-relative files or source_id/passage_id pairs')
            review_records.append((rid,review,review_path))
        except (OSError, ValueError, TypeError, KeyError) as exc:
            gap('submission_review', str(exc) + ': ' + str(rid), 'Submission Reviewer')
    manuscript_extent={}
    paper = manifest.get('manuscript', {})
    if not isinstance(paper,dict):paper={}
    try:
        from research.agents.artifacts import equal_files
        compile_id=paper.get('compile_run_id')
        run=run_by_id.get(compile_id,{})
        if not completed(compile_id) or run.get('kind') not in ('paper_compile','paper_generate'):
            raise ValueError('No actual completed manuscript compilation run')
        source = _path(root, paper['source_path']); pdf = _path(root, paper['pdf_path'])
        metrics=run.get('metrics',{})
        originals=metrics.get('compile_originals',{})
        run_root=_path(root,run['output_path'])
        for key,path in (('paper_source',source),('pdf_path',pdf)):
            if key not in originals or _path(root,metrics.get(key))!=path or not equal_files(path,_path(run_root,originals[key])):
                raise ValueError('Recompile to verify the current manuscript source and PDF.')
        for rid,review,review_path in review_records:
            inspected=review.get('reviewed_run_ids',[])
            required=measured_runs|set(analysis_ids)|{compile_id}
            if not isinstance(inspected,list) or not required<=set(inspected):
                gap('review_coverage','Independent review '+str(rid)+' must inspect every referenced experiment/analysis and the actual final compile run.','Submission Reviewer')
            latest_material=max([source.stat().st_mtime,pdf.stat().st_mtime,*[p.stat().st_mtime for p in raw_cache]])
            if review_path.stat().st_mtime<latest_material:
                gap('stale_submission_review','Independent review '+str(rid)+' predates changed manuscript or measurement artifacts; review the current evidence.','Submission Reviewer')
        layout = _load(_path(root, paper['layout_report']))
        with pdf.open('rb') as stream:
            if stream.read(4)!=b'%PDF':
                raise ValueError('Invalid manuscript PDF')
        if layout.get('actual_compilation') is not True or layout.get('issues') or layout.get('status') != 'passed':
            raise ValueError('Compiled layout still needs inspection or repairs')
        from pypdf import PdfReader
        manuscript_extent=_main_extent([page.extract_text() or '' for page in PdfReader(str(pdf)).pages])
        for name,target in length_targets.items():
            if manuscript_extent[name]<target:
                gap('manuscript_'+name,f"Actual manuscript {name}: {manuscript_extent[name]}; accepted-paper median: {target}. Expand the substantive methods/evidence within the actual venue limits.",'Writer')
        # Duties and anchors come from the actual structured draft and compiler
        # auxiliary report, rather than an agent's claimed image count.
        draft=_load(source.parent/'draft.json')
        if draft.get('manuscript_type')!='full_paper':
            raise ValueError('A demo or measurement excerpt cannot satisfy full-submission manuscript delivery')
        from research.paper.structure import FULL_PAPER_ROLES
        roles={section.get('role') for section in draft.get('sections',[]) if isinstance(section,dict)}
        if not FULL_PAPER_ROLES<=roles:
            gap('full_paper_sections','The actual full manuscript lacks substantive section roles: '+', '.join(sorted(FULL_PAPER_ROLES-roles))+'.','Writer')
        from research.paper.structure import section_blocks
        visuals=[(section.get('role'),block) for section in draft['sections'] for block in section_blocks(section) if block['type'] in ('table','figure')]
        placements=_load(_path(root,paper.get('placement_report',str((source.parent/'placement_report.json').relative_to(root)))))
        observed_placements=placements.get('placements',[])
        if placements.get('status')!='passed' or not observed_placements:
            gap('visual_placement','Inspect and repair actual compiled figure/table positions relative to their argumentative paragraph anchors.','Layout Reviewer')
        by_label={p.get('label'):p for p in observed_placements}
        for role,block in visuals:
            position=by_label.get(block.get('label'),{})
            if not position.get('has_local_reference') or position.get('page_distance') not in (0,1):
                gap('unverified_visual_anchor','Verify the actual numbered reference and page proximity for '+str(block.get('label'))+'.','Layout Reviewer')
            if block.get('argumentative_duty') not in profile['experiment_duties']:
                gap('visual_duty','Record the scientific argumentative duty of '+str(block.get('label'))+' in its block and adjacent prose.','Writer')
        if not any(role=='results' and block['type']=='table' and block.get('argumentative_duty')=='effectiveness' for role,block in visuals):
            gap('main_results_table','Provide the substantive measured baseline/candidate comparison table in Results with its effectiveness argument.','Writer')
        if not any(role in ('introduction','method') and block['type']=='figure' and block.get('argumentative_duty')=='mechanism' for role,block in visuals):
            gap('mechanism_visual','Provide the necessary method/introductory mechanism diagram next to its substantive explanation.','Figure Designer')
        if not any(role=='results' and block['type']=='figure' for role,block in visuals):
            gap('analysis_visual','Provide an analysis figure that explains the measured results and uncertainty; preserve the full relevant comparator/data coverage.','Figure Designer')
    except (OSError, ValueError, TypeError, KeyError) as exc:
        gap('compiled_manuscript', str(exc), 'Writer')
    return {'status': 'ready' if not gaps else 'needs_revision', 'ready': not gaps,
            'profile': profile, 'manifest_path': manifest_path, 'gaps': gaps,
            'targets': {**targets, 'independent_units': unit_target,**length_targets},
            'comparable_scale_counts':{**{k:len(values) for k,values in compatible_values.items()},'independent_units':len(unit_values)},
            'counts': {'accepted_papers': len(peers), 'datasets': len(datasets), 'baselines': len(baselines),
                       'seeds': len(seeds), 'ablations': len(ablations), 'required_cells': len(expected_cells),
                       'measured_cells': len(observed), 'remaining_cells': len(missing_cells),**manuscript_extent},
            'remaining_cells': [dict(zip(('dataset', 'method', 'seed', 'study'), key)) for key in sorted(missing_cells, key=str)][:100],
            'verification_scope': 'Actual file, source and execution coverage; reviewer judgments require scientific assessment and do not guarantee acceptance.'}
