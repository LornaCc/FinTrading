"""One predeclared offline associated-read experiment; no model/network requests."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from evals.associated_read import evaluate
from evals.corpus import project_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--parser-cache', default='data/evaluations/seed-preparation-20261021/production-parser')
    parser.add_argument('--output', default='data/evaluations/associated-read-v3-20261022')
    args = parser.parse_args()
    try:
        result = evaluate(ROOT, project_path(ROOT, args.output), project_path(ROOT, args.parser_cache))
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, OSError) as error:
        parser.exit(2, str(error) + '\n')


if __name__ == '__main__':
    main()
