"""Offline production-parser/index evaluation with independent original-page anchors."""
import gzip
import hashlib
import json
from pathlib import Path
import time

from app.db import init_db, db_conn
from app.ingestion.chunker import Paragraph
from app.ingestion.ingest import _store_source
from app.ingestion.pdfs import parse_pdf_source, PARSER_VERSION
from app.search.index import search_chunks
from .dataset import load_cases
from .graders import calibration, evidence_score
from .network import frozen_network
from .runtime import atomic_json


def paragraphs(root, doc, cache=None):
    if cache:
        summary = json.loads((cache/'summary.json').read_text())
        for relative,digest in summary['source_code_sha256'].items():
            if hashlib.sha256((root/relative).read_bytes()).hexdigest() != digest:
                raise ValueError('parser cache code fingerprint mismatch: '+relative)
        source = next(item for item in summary['sources'] if item['id'] == doc['document_id'])
        if source['status'] != 'completed' or source['source_sha256'] != doc['sha256']:
            raise ValueError('parser cache raw identity/status mismatch')
        path = cache/(doc['document_id']+'-full-output.json.gz')
        with gzip.open(path,'rt',encoding='utf-8') as handle:
            data = json.load(handle)
        items = [Paragraph(**value) for value in data['paragraphs']]
        if not all(item.metadata.get('content_sha256') == doc['sha256'] for item in items):
            raise ValueError('parser cache paragraph identities mismatch')
        return items, {'path':str(path.relative_to(root)),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
    return parse_pdf_source((root/doc['path']).read_bytes()), None


def seed_database(root, db, documents, parsed):
    init_db(db)
    mapping = {}
    with db_conn(db) as conn:
        for identity,doc in documents.items():
            sid = 'Seval_'+identity.replace('-','_')
            body = (root/doc['path']).read_bytes()
            _store_source(conn,source_id=sid,kind='upload',name=doc['entity']+'2024年度报告',
                url=doc['source_url'],publish_date=doc['disclosed_on'],
                content_hash=hashlib.sha256(PARSER_VERSION.encode()+b'\0'+body).hexdigest(),
                status='ready',error=None,size_bytes=len(body),paragraphs=parsed[identity])
            mapping[identity] = sid
    return mapping


def evaluate(root,output,cache=None,ks=(5,8,10)):
    if output.exists():
        raise ValueError('output directory exists; refusing overwrite')
    cases,gold,documents = load_cases(root,'rag')
    output.mkdir(parents=True)
    samples=json.loads((root/'evals/gold/grader_calibration.json').read_text())
    calibration_result=calibration(samples)
    atomic_json(output/'grader-calibration.json',calibration_result)
    if calibration_result['false_accepts'] or calibration_result['false_rejects']:
        raise ValueError('independent numeric grader calibration failed')
    results=[];cache_records={};start=time.monotonic()
    with frozen_network():
        parsed={}
        for identity,doc in documents.items():
            parsed[identity],cache_records[identity]=paragraphs(root,doc,cache)
        for case in cases:
            db=output/(case['case_id']+'.sqlite')
            selected={key:documents[key] for key in case['allowed_document_ids']}
            mapping=seed_database(root,db,selected,parsed)
            expected=gold[case['case_id']]
            all_paragraphs=[{'document_id':identity,'page':item.page,'text':item.text}
                for identity in selected for item in parsed[identity]]
            record={'case_id':case['case_id'],'category':case['primary_category'],
                    'answerability':case['answerability'],'annotation_status':'candidate_not_human_reviewed',
                    'parser_anchor_retention':evidence_score(all_paragraphs,expected),'queries':{}}
            reverse={sid:identity for identity,sid in mapping.items()}
            with db_conn(db) as conn:
                for origin,query in case['queries'].items():
                    rows,_=search_chunks(conn,query,list(mapping.values()),limit=max(ks),include_score=True)
                    hits=[{'document_id':reverse[row['source_id']],'page':row['page'],
                           'chunk_id':row['id'],'text':row['text'],'score':row['retrieval_score']}
                          for row in rows]
                    record['queries'][origin]={'query':query,'hits':hits,
                        'at_k':{str(k):evidence_score(hits,expected,limit=k) for k in ks}}
            results.append(record)
    with (output/'cases.jsonl').open('x') as handle:
        for item in results:handle.write(json.dumps(item,ensure_ascii=False)+'\n')
    metrics={}
    for origin in ('original','manual_keywords'):
        metrics[origin]={}
        for k in ks:
            scores=[case['queries'][origin]['at_k'][str(k)] for case in results
                    if case['queries'][origin]['at_k'][str(k)]['applicable']]
            metrics[origin][str(k)]={'n':len(scores),
                'evidence_recall':sum(item['recall'] for item in scores)/len(scores) if scores else None,
                'complete_evidence':sum(item['complete'] for item in scores)/len(scores) if scores else None}
    manifest={'mode':'component','model_calls':0,'external_data_network_calls':0,
        'case_count':len(cases),'candidate_not_human_reviewed':True,'parser_cache':cache_records,
        'elapsed_seconds':time.monotonic()-start,'metrics':metrics,
        'metric_scope':'normalized lexical anchors bound to original file hash and physical page; semantic table correctness is not inferred',
        'ndcg':{'status':'unscored','reason':'no frozen pooled qrels yet'},
        'input_hashes':{str(path.relative_to(root)):hashlib.sha256(path.read_bytes()).hexdigest()
            for path in [root/'evals/cases/rag.jsonl',root/'evals/gold/rag.json',root/'evals/corpus/manifest.json']}}
    manifest['source_hashes']={str(path.relative_to(root)):hashlib.sha256(path.read_bytes()).hexdigest()
        for path in [root/'evals/graders.py',root/'evals/component.py',root/'app/search/index.py',root/'app/search/tokenizer.py']}
    atomic_json(output/'metrics.json',manifest)
    rows=[]
    for origin,scores in metrics.items():
        for k,value in scores.items():
            rows.append(f"| {origin} | {k} | {value['n']} | {value['evidence_recall']:.3f} | {value['complete_evidence']:.3f} |")
    (output/'report.md').write_text('# 小样本文档检索预检\n\n候选题集，未获得人类审核。共6题，其中真实缺失题不进入检索召回分母；未测回答质量。\n\n'
        '| 查询条件 | K | 适用题数 | 原始证据锚点召回 | 完整证据集合比例 |\n|---|---:|---:|---:|---:|\n'+'\n'.join(rows)
        +'\n\n人工关键词是查询敏感性诊断。指标按原文件身份、物理页和完整文本锚点计算，未声称表格语义正确率。nDCG 因缺少冻结 qrels 保持未评分。逐题结果、候选顺序、分数和失败均见 cases.jsonl。\n',encoding='utf-8')
    return manifest
