"""Fail-before-model validation and separate loading of public cases and gold."""
import hashlib
import json
from pathlib import Path
from .corpus import CorpusError, load_manifest, project_path, verify_corpus
from .graders import decimal

BACKGROUND_NUMERIC_CAMPAIGN = 'background-numeric-v3-20261022'
BACKGROUND_PHASE_QUOTAS = {'main':3, 'research':18, 'report_repair':3,
                           'semantic_review':1, 'final_reply':4, 'judge':1}
BACKGROUND_PROTECTED_INPUT = {'final_reply':65536, 'judge':16384}
BACKGROUND_LEDGER = 'data/evaluations/background-numeric-v3-20261022.request-ledger.json'
BACKGROUND_TRIAL_MARKER = 'data/evaluations/background-numeric-v3-20261022.trial-started.json'


def load_cases(root, suite, bundle=None):
    folder = project_path(root, bundle) if bundle else None
    path = folder/f'{suite}.jsonl' if folder else root/'evals/cases'/f'{suite}.jsonl'
    gold_path = folder/f'{suite}-gold.json' if folder else root/'evals/gold'/f'{suite}.json'
    if folder:
        frozen = json.loads((folder/'manifest.json').read_text())
        for name in (path.name, gold_path.name):
            if hashlib.sha256((folder/name).read_bytes()).hexdigest() != frozen['sha256'][name]:
                raise CorpusError('frozen dataset fingerprint mismatch: '+name)
    try:
        cases = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        gold = json.loads(gold_path.read_text())
    except (OSError, ValueError) as error:
        raise CorpusError('cannot read case/gold dataset: '+str(error)) from error
    manifest = load_manifest(root/'evals/corpus/manifest.json',root)
    documents = {doc['document_id']:doc for doc in manifest['documents']}
    ids, groups = set(), {}
    for case in cases:
        required = {'case_id','suite','primary_category','tags','split','group_id','turns',
                    'allowed_document_ids','as_of','answerability','annotation_provenance'}
        if not isinstance(case,dict) or required - case.keys() or case['case_id'] in ids:
            raise CorpusError('incomplete case or duplicate case_id')
        ids.add(case['case_id'])
        if case['suite'] != suite or case['split'] not in {'dev','holdout'}:
            raise CorpusError('invalid case suite or split')
        if not isinstance(case['turns'],list) or not case['turns'] or any(not isinstance(turn,str) or not turn.strip() for turn in case['turns']):
            raise CorpusError('turns must be a nonempty string list')
        if any(identity not in documents for identity in case['allowed_document_ids']):
            raise CorpusError('case refers to unknown document')
        if case['case_id'] not in gold:
            raise CorpusError('missing independent gold: '+case['case_id'])
        for identity in case['allowed_document_ids']:
            if identity in groups and groups[identity] != case['split']:
                raise CorpusError('document leaks between development and holdout')
            groups[identity] = case['split']
        expected = gold[case['case_id']]
        if not isinstance(expected.get('rubric'),list) or not expected['rubric']:
            raise CorpusError('missing task rubric')
        for evidence_set in expected.get('evidence_sets',[]):
            if not evidence_set:
                raise CorpusError('empty evidence set')
            for anchor in evidence_set:
                identity = anchor.get('document_id')
                if identity not in case['allowed_document_ids'] or not 1 <= anchor.get('page',0) <= documents[identity]['physical_pages']:
                    raise CorpusError('evidence outside allowed document/page')
                if anchor.get('raw_sha256') != documents[identity]['sha256'] or not anchor.get('tokens'):
                    raise CorpusError('unbound evidence identity or empty anchor')
        if case['answerability'] == 'answerable' and suite == 'rag' and not expected.get('evidence_sets'):
            raise CorpusError('answerable document case has no original evidence')
        for fact in expected.get('financial_facts',[]):
            for key in ('entity','metric','period','scope','currency','unit','value'):
                if not fact.get(key):
                    raise CorpusError('incomplete financial gold dimension: '+key)
            decimal(fact['value'])
        if 'queries' in case:
            if case['queries'].get('original') != case['turns'][0]:
                raise CorpusError('original query differs from public question')
    if set(gold) != ids:
        raise CorpusError('case/gold ID sets differ')
    return cases, gold, documents


def validate_all(root):
    manifest = load_manifest(root/'evals/corpus/manifest.json',root)
    verify_corpus(manifest,root)
    loaded = {suite:load_cases(root,suite) for suite in ('rag','agent')}
    splits = {}
    for cases,_,_ in loaded.values():
        for case in cases:
            for doc in case['allowed_document_ids']:
                if doc in splits and splits[doc] != case['split']:
                    raise CorpusError('cross-suite document split leakage')
                splits[doc] = case['split']
    return {suite:len(value[0]) for suite,value in loaded.items()}


def load_config(root,path):
    config = json.loads(project_path(root,path).read_text())
    if config.get('mode') != 'agent_frozen' or config.get('repeats') != 1:
        raise CorpusError('first model trial must be agent_frozen, one repeat')
    limits = config.get('budget',{})
    ceilings = {'max_requests':30,'max_input_tokens':1000000,'max_output_tokens':100000,
                'output_per_request':4096,'seconds':1800,'case_seconds':600}
    if set(limits) != set(ceilings):
        raise CorpusError('incomplete smoke budget')
    for key,maximum in ceilings.items():
        if type(limits[key]) is not int or not 0 < limits[key] <= maximum:
            raise CorpusError('invalid or enlarged smoke budget: '+key)
    repair = config.get('campaign') == 'repair-v2'
    background = config.get('campaign') == BACKGROUND_NUMERIC_CAMPAIGN
    if (repair or background) and config.get('dataset_bundle') != 'evals/versions/agent-repair-v2':
        raise CorpusError('repair campaign must use its frozen scenario version')
    count = 1 if background else (5 if repair else 2)
    if not isinstance(config.get('case_ids'),list) or len(config['case_ids']) != count or len(set(config['case_ids'])) != count:
        raise CorpusError('trial scenario count differs from its frozen campaign')
    if background:
        if config['case_ids'] != ['background-v2-001']:
            raise CorpusError('background campaign must select only background-v2-001')
        if (config.get('request_ledger') != BACKGROUND_LEDGER
                or config.get('trial_start_marker') != BACKGROUND_TRIAL_MARKER
                or config.get('phase_quotas') != BACKGROUND_PHASE_QUOTAS
                or config.get('protected_input_tokens') != BACKGROUND_PROTECTED_INPUT):
            raise CorpusError('background campaign ledger or frozen phase budget differs')
        if config['budget']['max_requests'] != sum(BACKGROUND_PHASE_QUOTAS.values()):
            raise CorpusError('background phase quotas must share the fixed 30 request ceiling')
        cases, _, _ = load_cases(root, 'agent', config['dataset_bundle'])
        selected = next(case for case in cases if case['case_id'] == 'background-v2-001')
        if selected.get('scenario_mode') != 'background_research' or not selected.get('completion_followup'):
            raise CorpusError('background scenario must retain its frozen task and completion readback')
    if repair:
        cases,_,_=load_cases(root,'agent',config['dataset_bundle'])
        if config['case_ids'] != [case['case_id'] for case in cases]:
            raise CorpusError('repair scenario selection differs from frozen bundle')
    return config
