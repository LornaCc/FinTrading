"""Audit saved actual model inputs; no model or data-network calls."""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from evals.corpus import project_path
from evals.dataset import load_cases
from evals.runtime import atomic_json
from evals.visibility import context_visibility


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', required=True)
    parser.add_argument('--dataset-bundle', default='evals/versions/agent-repair-v2')
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    try:
        run, output = project_path(ROOT, args.run), project_path(ROOT, args.output)
        if output.exists():
            raise ValueError('output already exists')
        cases, gold, _ = load_cases(ROOT, 'agent', args.dataset_bundle)
        by_id = {case['case_id']: case for case in cases}
        aliases = {case['baseline_case_id']: case for case in cases if case.get('baseline_case_id')}
        manifest = json.loads((run/'manifest.json').read_text())
        budget = json.loads((run/'budget.json').read_text())
        results = []
        for identity in manifest['selected_case_ids']:
            case = by_id.get(identity) or aliases.get(identity)
            if not case:
                raise ValueError('no explicit same-task mapping for saved case: '+identity)
            path = run/identity
            artifact = json.loads((path/'artifacts.json').read_text())
            database = path/'evaluation.sqlite'
            if 'tool_payloads' not in artifact and database.exists():
                # Older runs logged full payloads in SQLite rather than events.
                # Read the isolated evaluation DB only; original artifacts stay intact.
                with sqlite3.connect(database.resolve().as_uri()+'?mode=ro', uri=True) as conn:
                    conn.row_factory = sqlite3.Row
                    artifact['tool_payloads'] = [dict(row) for row in conn.execute('SELECT * FROM tool_result_payloads')]
            records = [json.loads(line) for line in (path/'model-trace.jsonl').read_text().splitlines() if line.strip()]
            mapping = {key: 'Seval_'+key.replace('-', '_') for key in case['allowed_document_ids']}
            first = next(message['job_id'] for message in artifact['messages'] if message['role'] == 'user')
            first_artifact = {**artifact, 'events': [event for event in artifact['events'] if event['job_id'] == first],
                'tool_payloads': [row for row in artifact.get('tool_payloads', []) if row['job_id'] == first]}
            first_trace = [record for record in records if record.get('job_id') == first]
            first_usage = [record for record in budget['records'] if record.get('job_id') == first]
            first_job = next(job for job in artifact['jobs'] if job['id'] == first)
            results.append({'saved_case_id': identity, 'gold_case_id': case['case_id'],
                'whole_scenario': context_visibility(records, artifact, gold[case['case_id']], mapping),
                'first_turn': context_visibility(first_trace, first_artifact, gold[case['case_id']], mapping),
                'first_turn_execution_status': first_job['status'],
                'first_turn_model_requests': len(first_usage),
                'first_turn_input_tokens': sum(record['prompt_tokens'] for record in first_usage)
                    if all(record['prompt_tokens'] is not None for record in first_usage) else None,
                'first_turn_output_tokens': sum(record['completion_tokens'] for record in first_usage)
                    if all(record['completion_tokens'] is not None for record in first_usage) else None,
                'isolated_database_sha256': hashlib.sha256(database.read_bytes()).hexdigest() if database.exists() else None,
                'trace_sha256': hashlib.sha256((path/'model-trace.jsonl').read_bytes()).hexdigest()})
        output.mkdir(parents=True)
        atomic_json(output/'visibility.json', {'mode': 'saved_actual_context_audit', 'model_calls_added': 0,
            'run': str(run.relative_to(ROOT)), 'dataset_bundle': args.dataset_bundle,
            'gold_sha256': hashlib.sha256((ROOT/args.dataset_bundle/'agent-gold.json').read_bytes()).hexdigest(),
            'scorer_sha256': hashlib.sha256((ROOT/'evals/visibility.py').read_bytes()).hexdigest(),
            'case_results': results})
        print(json.dumps([{'case_id': row['saved_case_id'],
            'first_turn_input_tokens': row['first_turn_input_tokens'],
            'first_read': row['first_turn']['first_target_read'],
            'best_context': row['first_turn']['actual_context_best_snapshot']}
            for row in results], ensure_ascii=False))
    except (ValueError, OSError) as error:
        parser.exit(2, str(error)+'\n')


if __name__ == '__main__':
    main()
