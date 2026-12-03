"""Offline corpus integrity and candidate case/gold validation; never calls a model."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from evals.corpus import CorpusError, load_manifest, project_path, verify_corpus


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--suite', choices=['corpus','rag','agent','all'], required=True)
    parser.add_argument('--manifest', default='evals/corpus/manifest.json')
    args = parser.parse_args(argv)
    try:
        path = project_path(ROOT, args.manifest)
        manifest = load_manifest(path, ROOT)
        documents = verify_corpus(manifest, ROOT)
        suites = {}
        if args.suite != 'corpus':
            from evals.dataset import load_cases, validate_all
            suites = validate_all(ROOT) if args.suite == 'all' else {args.suite:len(load_cases(ROOT,args.suite)[0])}
        print(json.dumps({'suite': 'corpus', 'status': 'passed',
                          'manifest_sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                          'document_count': len(documents),
                          'physical_pages': sum(doc['physical_pages'] for doc in documents),
                          'model_calls': 0, 'network_calls': 0,
                          'quality_evaluation': False}, ensure_ascii=False, indent=2))
        if suites:
            print(json.dumps({'case_counts':suites,'review_status':'candidate_agent_visual_not_human'},ensure_ascii=False))
    except (CorpusError, OSError, ValueError) as error:
        parser.exit(2, 'corpus validation failed: ' + str(error) + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
