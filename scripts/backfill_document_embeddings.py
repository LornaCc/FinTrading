"""Build or resume material embeddings in an existing research-agent database."""
import argparse
from dataclasses import replace
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings
from app.db import db_conn, init_db
from app.search.dense import build_source


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, help='默认使用 DATA_DIR/app.db')
    parser.add_argument('--source-id', action='append', help='可重复指定；默认补建所有就绪来源')
    parser.add_argument('--model-dir', type=Path)
    parser.add_argument('--device', choices=('cpu', 'mps'))
    args = parser.parse_args()
    settings = get_settings()
    db = args.db or settings.db_path
    if not db.is_file():
        parser.error(f'数据库不存在：{db}')
    settings = replace(settings, bge_m3_model_dir=str(args.model_dir or settings.bge_m3_model_dir),
                       bge_m3_device=args.device or settings.bge_m3_device)
    init_db(db)
    with db_conn(db) as conn:
        available = {row[0] for row in conn.execute("SELECT id FROM sources WHERE status='ready' ORDER BY id")}
    invalid = set(args.source_id or []) - available
    if invalid:
        parser.error(f'来源不存在或未就绪：{", ".join(sorted(invalid))}')
    failed = False
    for source_id in dict.fromkeys(args.source_id or sorted(available)):
        try:
            result = build_source(db, source_id, settings)
        except Exception as error:
            failed = True
            result = {'source_id': source_id, 'status': 'failed', 'error': str(error)}
        print(json.dumps(result, ensure_ascii=False), flush=True)
    return int(failed)


if __name__ == '__main__':
    sys.exit(main())
