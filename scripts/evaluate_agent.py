"""Explicit bounded frozen-model trial; dry-run is the default."""
import argparse
import json
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from evals.corpus import project_path
from evals.dataset import validate_all,load_cases,load_config


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode',choices=['agent_frozen'],default='agent_frozen')
    parser.add_argument('--split',choices=['dev'],default='dev')
    parser.add_argument('--budget-config',default='evals/configs/agent_smoke.json')
    parser.add_argument('--case-ids',nargs='+')
    parser.add_argument('--repeats',type=int,default=1)
    group=parser.add_mutually_exclusive_group()
    group.add_argument('--dry-run',action='store_true')
    group.add_argument('--enable-model-calls',action='store_true')
    parser.add_argument('--parser-cache')
    parser.add_argument('--output')
    args=parser.parse_args()
    try:
        counts=validate_all(ROOT)
        config=load_config(ROOT,args.budget_config)
        if args.repeats!=config['repeats'] or args.case_ids and args.case_ids!=config['case_ids']:
            raise ValueError('selection or repeats differs from frozen two-scenario configuration')
        cases,_,_=load_cases(ROOT,'agent',config.get('dataset_bundle'))
        counts['agent_selected_bundle']=len(cases)
        if any(identity not in {case['case_id'] for case in cases} for identity in config['case_ids']):
            raise ValueError('selected case is missing')
        output=project_path(ROOT,args.output) if args.output else None
        if output and output.exists():raise ValueError('output already exists')
        if not args.enable_model_calls:
            print(json.dumps({'mode':'dry_run','case_counts':counts,'selected_case_ids':config['case_ids'],
                'budget':config['budget'],'model_calls':0,'network_calls':0,'gold_in_model_context':False},ensure_ascii=False,indent=2))
            return 0
        if output is None:raise ValueError('real calls require a new --output directory')
        from evals.agent import run_supervised
        result=run_supervised(ROOT,output,config,project_path(ROOT,args.parser_cache) if args.parser_cache else None)
        print(json.dumps({key:result[key] for key in ('planned_trials','valid_trials','invalid_trials','passes','scored_trials','worker_exitcode')},ensure_ascii=False))
        return 0 if result['invalid_trials']==0 and result['scored_trials']==result['valid_trials'] else 1
    except (ValueError,OSError) as error:
        parser.exit(2,str(error)+'\n')


if __name__=='__main__':raise SystemExit(main())
