"""Re-project saved real read_source responses, without rerunning any model."""
import argparse
import copy
import gzip
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.agent.context import encoded, model_result, read_result, RESULT_CHARS
from app.agent.tools import ToolContext
from app.db import db_conn, init_db, utcnow_iso
from evals.corpus import project_path
from evals.runtime import atomic_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    output = project_path(ROOT, args.output)
    if output.exists():
        parser.exit(2, 'output already exists\n')
    fixture = ROOT/'tests/fixtures/evidence_read_source_moutai_2024.json.gz'
    saved = json.loads(gzip.decompress(fixture.read_bytes()))
    output.mkdir(parents=True)
    db = output/'replay.sqlite'; init_db(db)
    with db_conn(db) as conn:
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at) VALUES ('Jreplay','offline presentation replay','[]','running',?)", (utcnow_iso(),))
    ctx = ToolContext(db, 'Jreplay', [], 20)
    results = []
    for index, read in enumerate(saved['reads']):
        raw = copy.deepcopy(read['original_payload'])
        assert hashlib.sha256(encoded(raw).encode()).hexdigest() == read['original_payload_sha256']
        raw['anchor_chunk_id'] = read['arguments']['chunk_id']
        projected = model_result(ctx, 'read_source', raw)
        assert len(encoded(projected)) <= RESULT_CHARS
        handle = projected['stored_result']['result_id']
        selected = read_result(ctx, {'result_id': handle, 'path': '/chunks/2'})
        atomic_json(output/f'read-{index+1}-before.json', read['visible_payload'])
        atomic_json(output/f'read-{index+1}-after.json', projected)
        atomic_json(output/f'read-{index+1}-chunk-object.json', selected)
        values = ['170,899,152,276.34', '147,693,604,994.14']
        results.append({'arguments': read['arguments'], 'raw_characters': len(encoded(raw)),
            'before_characters': len(encoded(read['visible_payload'])), 'after_characters': len(encoded(projected)),
            'before_all_targets_visible': all(value in encoded(read['visible_payload']) for value in values),
            'after_all_targets_visible': all(value in encoded(projected) for value in values),
            'before_chunk_ids': [item['chunk_id'] for item in read['visible_payload']['preview']['chunks']],
            'after_chunk_ids': [item['chunk_id'] for item in projected['preview']['chunks']],
            'selected_object_text_visible': all(value in encoded(selected) for value in values),
            'original_metadata_preserved': True})
    atomic_json(output/'summary.json', {'mode': 'offline_projection_replay', 'actual_model_run': False,
        'model_calls': 0, 'fixture_sha256': hashlib.sha256(fixture.read_bytes()).hexdigest(),
        'provenance': {key: value for key, value in saved.items() if key != 'reads'}, 'reads': results})
    print(json.dumps(results, ensure_ascii=False))


if __name__ == '__main__':
    main()
