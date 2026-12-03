"""Add an offline audit to a saved trial; preserve all original scores and traces."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from evals.agent_checks import research_checks
from evals.corpus import project_path
from evals.dataset import load_cases
from evals.runtime import atomic_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', required=True)
    parser.add_argument('--dataset-bundle')
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    try:
        run, output = project_path(ROOT, args.run), project_path(ROOT, args.output)
        if output.exists():
            raise ValueError('output already exists')
        manifest = json.loads((run/'manifest.json').read_text())
        for relative, digest in manifest['input_hashes'].items():
            if hashlib.sha256(project_path(ROOT, relative).read_bytes()).hexdigest() != digest:
                raise ValueError('saved run input differs from current audit input: '+relative)
        cases, gold, _ = load_cases(ROOT, 'agent', args.dataset_bundle)
        public = {case['case_id']: case for case in cases}
        aliases = {case['baseline_case_id']: case for case in cases if case.get('baseline_case_id')}
        results, hashes = [], {}
        for identity in manifest['selected_case_ids']:
            path = run/identity
            original = json.loads((path/'result.json').read_text())
            artifact = json.loads((path/'artifacts.json').read_text())
            case = public.get(identity) or aliases.get(identity)
            if case is None:
                raise ValueError('saved case has no explicit same-task gold mapping: '+identity)
            row = {'case_id': identity, 'gold_case_id': case['case_id'], 'original_result': original}
            if case['primary_category'] == '完整研究' or case.get('scenario_mode') == 'direct_qa':
                mapping = {key: 'Seval_'+key.replace('-', '_')
                           for key in case['allowed_document_ids']}
                checks, reasons = research_checks(case, gold[case['case_id']], artifact, mapping)
                if any(job['status'] != 'succeeded' for job in artifact['jobs']):
                    reasons.insert(0, 'execution_failed')
                unresolved = any(item['status'] == 'unknown' for item in checks.values())
                row.update(deterministic_checks=checks, corrected_reason_codes=reasons,
                    corrected_quality_status='fail' if reasons else 'unscored' if unresolved else original['quality_status'],
                    scoring_scope='deterministic recheck with original machine judge retained; no new semantic judge',
                    correction='Empty unit is derived only from the explicit subtraction/division expression; '
                        'requested display precision and natural citations or canonical claims are checked.')
                if case.get('scenario_mode') == 'direct_qa':
                    row['target_coverage'] = 'direct QA; no child or readback requirement'
                elif not any(job['mode'] != 'chat' for job in artifact['jobs']):
                    row['target_coverage'] = 'child research was not exercised'
                    row['scenario_design_issue'] = 'Legacy question permits direct lookup; missing delegation alone is not an answer error.'
            else:
                row.update(corrected_quality_status=original['quality_status'],
                           corrected_reason_codes=original['reason_codes'],
                           scoring_scope='original machine judge retained; no fresh model or human review')
            results.append(row)
            for name in ('result.json', 'artifacts.json', 'model-trace.jsonl'):
                file = path/name
                hashes[str(file.relative_to(ROOT))] = hashlib.sha256(file.read_bytes()).hexdigest()
        output.mkdir(parents=True)
        atomic_json(output/'audit.json', {'mode': 'offline_saved_artifact_audit',
            'model_calls': 0, 'original_run': str(run.relative_to(ROOT)),
            'original_files_modified': False, 'human_reviewed': False,
            'audit_dataset_bundle': args.dataset_bundle,
            'original_input_hashes': manifest['input_hashes'], 'artifact_hashes': hashes,
            'checker_sha256': hashlib.sha256((ROOT/'evals/agent_checks.py').read_bytes()).hexdigest(),
            'cases': results})
        print(json.dumps({'model_calls': 0, 'cases': [
            {'case_id': row['case_id'], 'quality_status': row['corrected_quality_status'],
             'reason_codes': row['corrected_reason_codes']} for row in results]}, ensure_ascii=False))
        return 0
    except (ValueError, OSError) as error:
        parser.exit(2, str(error)+'\n')


if __name__ == '__main__':
    raise SystemExit(main())
