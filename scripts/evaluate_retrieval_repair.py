"""Compare legacy strict FTS against bounded production retrieval, offline only."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from evals.corpus import project_path
from evals.retrieval_repair import evaluate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', default='evals/versions/evidence-v2')
    parser.add_argument('--parser-cache', required=True)
    parser.add_argument('--k', nargs='+', type=int, default=[8])
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    try:
        result = evaluate(ROOT, project_path(ROOT, args.output), project_path(ROOT, args.version),
                          project_path(ROOT, args.parser_cache), tuple(args.k))
    except (ValueError, OSError, KeyError) as error:
        parser.exit(2, str(error) + '\n')
    print(json.dumps({'output': args.output, 'case_count': result['case_count'],
                      'metrics': result['metrics'],
                      'unanswerable_candidates': result['unanswerable_candidates']},
                     ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
