"""Independent reference checks. No production verifier or calculator is used."""
from decimal import Decimal, InvalidOperation
import re
import unicodedata

SCALES = {'元':Decimal(1),'千元':Decimal(1000),'万元':Decimal(10000),'亿元':Decimal(100000000)}


def normalize(text):
    value=unicodedata.normalize('NFKC', str(text)).replace('人民币','CNY')
    return re.sub(r'[\s,，:：|]', '', value)


def decimal(value):
    if not isinstance(value, str):
        raise ValueError('financial values must be decimal strings')
    try:
        result = Decimal(value.replace(',', ''))
    except InvalidOperation as error:
        raise ValueError('invalid financial decimal') from error
    if not result.is_finite():
        raise ValueError('financial decimal must be finite')
    return result


def financial_fact(observed, expected):
    dimensions = ('entity','metric','period','scope','currency')
    errors = [key for key in dimensions if observed.get(key) != expected.get(key)]
    try:
        actual = decimal(observed.get('value')) * SCALES[observed.get('unit')]
        target = decimal(expected['value']) * SCALES[expected['unit']]
        if actual != target:
            errors.append('value_or_unit')
    except (ValueError, KeyError):
        errors.append('value_or_unit')
    return {'pass':not errors,'reason_codes':errors}


def evidence_score(chunks, gold, *, limit=None):
    if not gold.get('evidence_sets'):
        return {'recall':None,'complete':None,'matched':[], 'applicable':False}
    candidates = chunks if limit is None else chunks[:limit]
    pages={}
    for chunk in candidates:
        pages.setdefault((chunk['document_id'],chunk.get('page')),[]).append(chunk['text'])
    results = []
    for evidence_set in gold['evidence_sets']:
        matched = []
        for anchor in evidence_set:
            visible=normalize('\n'.join(pages.get((anchor['document_id'],anchor['page']),[])))
            supported=all(normalize(token) in visible for token in anchor['tokens'])
            if supported:
                matched.append(anchor['anchor_id'])
        results.append({'recall':len(matched)/len(evidence_set),
                        'complete':len(matched)==len(evidence_set), 'matched':matched,'applicable':True})
    return max(results,key=lambda item:(item['complete'],item['recall']))


def calibration(samples):
    results = [{'sample_id':item['sample_id'],'expected':item['should_pass'],
                'actual':financial_fact(item['observed'],item['expected'])['pass']}
               for item in samples]
    bad = [item for item in results if not item['expected']]
    good = [item for item in results if item['expected']]
    return {'kind':'deterministic_grader_calibration','errors':len(bad),'equivalents':len(good),
            'false_accepts':sum(item['actual'] for item in bad),
            'false_rejects':sum(not item['actual'] for item in good),'samples':results,
            'human_reviewed':False}
