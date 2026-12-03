"""Run offline candidate retrieval evaluation through the production index."""
import argparse
import json
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from evals.corpus import project_path,load_manifest,verify_corpus
from evals.component import evaluate


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--split',choices=['dev'],default='dev')
    parser.add_argument('--k',nargs='+',type=int,default=[5,8,10])
    parser.add_argument('--parser-cache',help='Explicit previously generated production-parser directory')
    parser.add_argument('--output',required=True)
    args=parser.parse_args()
    try:
        if not args.k or min(args.k)<1 or max(args.k)>20:raise ValueError('K must be 1..20')
        verify_corpus(load_manifest(ROOT/'evals/corpus/manifest.json',ROOT),ROOT)
        result=evaluate(ROOT,project_path(ROOT,args.output),
            project_path(ROOT,args.parser_cache) if args.parser_cache else None,tuple(sorted(set(args.k))))
        print(json.dumps({'output':args.output,'case_count':result['case_count'],'metrics':result['metrics']},ensure_ascii=False,indent=2))
    except (ValueError,OSError) as error:
        parser.exit(2,str(error)+'\n')


if __name__=='__main__':main()
