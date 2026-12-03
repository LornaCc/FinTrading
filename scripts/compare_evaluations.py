"""Compare saved component trials without calling models or external services."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from evals.comparison import compare
from evals.corpus import project_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', required=True)
    parser.add_argument('--candidate', required=True)
    parser.add_argument('--baseline-condition', default='original')
    parser.add_argument('--candidate-condition', default='original')
    parser.add_argument('--k', type=int, default=8)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    try:
        result = compare(project_path(ROOT, args.baseline), project_path(ROOT, args.candidate),
            project_path(ROOT, args.output), baseline_condition=args.baseline_condition,
            candidate_condition=args.candidate_condition, k=args.k)
        print(json.dumps({key: result[key] for key in ('applicable_cases', 'not_applicable_cases',
            'mean_recall_delta', 'mean_complete_delta', 'recall_regressions')}, ensure_ascii=False))
    except (ValueError, OSError) as error:
        parser.exit(2, str(error)+'\n')


if __name__ == '__main__':
    main()
