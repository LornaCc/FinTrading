"""Prepare pinned public seed PDFs; offline unless --download is explicit."""
import argparse
import json
from pathlib import Path
import sys

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from evals.corpus import CorpusError, prepare_corpus, project_path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', default='evals/corpus/manifest.json')
    parser.add_argument('--download', action='store_true', help='Fetch missing official PDFs and record acquisition times')
    parser.add_argument('--proxy', help='Explicit HTTP(S) proxy for downloads; never read from app .env')
    parser.add_argument('--output', help='New JSON integrity receipt, relative to project root')
    args = parser.parse_args(argv)
    try:
        output = project_path(ROOT, args.output) if args.output else None
        if output and output.exists():
            raise CorpusError('output already exists; refusing to overwrite it')
        result = prepare_corpus(project_path(ROOT, args.manifest), ROOT,
                                download=args.download, proxy=args.proxy)
        serialized = json.dumps(result, ensure_ascii=False, indent=2) + '\n'
        if output:
            output.parent.mkdir(parents=True, exist_ok=True)
            with output.open('x', encoding='utf-8') as handle:
                handle.write(serialized)
        print(serialized, end='')
    except (CorpusError, OSError, ValueError, httpx.HTTPError) as error:
        parser.exit(2, 'corpus preparation failed: ' + str(error) + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
