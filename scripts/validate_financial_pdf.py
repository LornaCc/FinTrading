"""Validate official financial PDFs using production parsing and evidence consumers.

This is an opt-in, offline acceptance run, not part of the ordinary unit suite.
Download the public reports from URLs in the fixture into a local directory,
then run from the project environment, for example:

    .venv/bin/python scripts/validate_financial_pdf.py --pdf-dir ./tmp/pdf-validation \
        --output-dir ./tmp/pdf-validation-results --verify-facts

No network, LLM calls or user database access occurs. Original PDFs are neither
bundled nor uploaded. Explicit unknown metadata remains a limitation; finding
four values does not establish accuracy of every financial table. A nonzero
exit status signals failed full parsing or a missing reference value. Detailed
consumer pending/rejected statuses are written separately for review.
"""
from pathlib import Path
import sys
import time
import json
import gzip
import hashlib
import traceback
import collections
import dataclasses
import platform
import importlib.metadata

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.ingestion.pdfs import parse_pdf_source, PARSER_VERSION
from app.ingestion.chunker import build_chunks, MAX_CHUNK_CHARS

import argparse
import decimal


def verify_fact_consumer(run, manifest):
    """Use a fresh local database; only verified facts may enter calculate."""
    from app.db import init_db, db_conn, utcnow_iso
    from app.ingestion.chunker import Paragraph
    from app.ingestion.ingest import _store_source
    from app.ingestion.pdfs import PARSER_VERSION
    from app.research_store import seed_job_sources
    from app.agent.tools import ToolContext, run_tool

    db = run / 'evidence.sqlite'
    if db.exists():
        raise SystemExit('Refusing to reuse an existing acceptance database.')
    init_db(db)
    job = 'Jpdf-real-benchmark'
    sources = {}
    allchunks = {}
    start = time.perf_counter()
    with db_conn(db) as conn:
        conn.execute(
            "INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at) "
            "VALUES (?,?,?,?,?,?)",
            (
                job,
                '核实真实年报中2024与2023营业收入差额',
                'research',
                '[]',
                'running',
                utcnow_iso(),
            ),
        )
        for src in manifest['sources']:
            artifact = run / f"{src['id']}-full-output.json.gz"
            if not artifact.exists():
                continue
            with gzip.open(artifact, 'rt', encoding='utf-8') as f:
                output = json.load(f)
            paragraphs = [Paragraph(**p) for p in output['paragraphs']]
            sid = 'Sreal_' + src['id']
            sources[src['id']] = sid
            _store_source(
                conn,
                source_id=sid,
                kind='url',
                name=src['issuer'] + src['report'],
                url=src['official_url'],
                publish_date=src['publication_date'],
                content_hash=hashlib.sha256(
                    PARSER_VERSION.encode() + b'\0' + Path(src['path']).read_bytes()
                ).hexdigest(),
                status='ready',
                error=None,
                size_bytes=src['bytes'],
                paragraphs=paragraphs,
            )
            allchunks[src['id']] = [
                dict(row)
                for row in conn.execute(
                    'SELECT * FROM chunks WHERE source_id=? ORDER BY seq', (sid,)
                )
            ]
        seed_job_sources(conn, job, list(sources.values()))
    ctx = ToolContext(db, job, list(sources.values()), 100)
    checks = []
    fact_by_year = {}
    cases = manifest['consumer_cases']
    for case in cases:
        selected = None
        for ch in allchunks.get(case['source_id'], []):
            if ch['page'] != case['page']:
                continue
            for table in json.loads(ch['metadata_json']).get('tables', []):
                for cell in table.get('cells', []):
                    if (
                        cell.get('value_text') == case['value']
                        and not cell.get('is_header')
                    ):
                        selected = (ch, table, cell)
                        break
                if selected:
                    break
            if selected:
                break
        if not selected:
            checks.append({
                'case': case,
                'result': {
                    'ok': False,
                    'status': 'unavailable',
                    'reason': 'No exact-valued cell on the expected page',
                },
            })
            continue
        ch, table, cell = selected
        payload = {
            'entity': case['entity'],
            'metric': case['metric'],
            'period_start': f"{case['year']}-01-01",
            'period_end': f"{case['year']}-12-31",
            'raw_number': cell['value_text'],
            'unit': case['unit'],
            'currency': 'CNY',
            'citation': {
                'source_id': sources[case['source_id']],
                'chunk_id': ch['id'],
                'page': ch['page'],
                'excerpt': ch['text'],
            },
            'cell': {
                'table_id': table['table_id'],
                'cell_id': cell['cell_id'],
            },
        }
        result = run_tool(
            ctx, 'register_financial_fact', json.dumps(payload, ensure_ascii=False)
        )
        checks.append({
            'case': case,
            'payload': payload,
            'result': result,
            'table_status': table['structure_status'],
            'table_warnings': table['warnings'],
        })
        if (
            case['source_id'] == manifest['calculation_reference']['source_id']
            and case['metric'] == manifest['calculation_reference']['metric']
            and result.get('ok')
            and result.get('status') == 'verified'
        ):
            fact_by_year[case['year']] = result['fact_id']
    calc = {
        'ok': False,
        'status': 'not_run',
        'reason': 'Both real revenue facts must be verified first',
    }
    if set(fact_by_year) == {2024, 2023}:
        calc = run_tool(
            ctx,
            'calculate',
            json.dumps({
                'expression': 'round(current - previous, 2)',
                'inputs': {
                    'current': {'fact_id': fact_by_year[2024]},
                    'previous': {'fact_id': fact_by_year[2023]},
                },
            }),
        )
        expected = decimal.Decimal(manifest['calculation_reference']['expected_decimal'])
        calc['independent_decimal_expected'] = str(expected)
        calc['matches_expected_at_cent'] = (
            calc.get('ok')
            and decimal.Decimal(str(calc['result'])).quantize(decimal.Decimal('0.01'))
            == expected
        )
    summary = {
        'db_path': str(db),
        'job_id': job,
        'source_ids': sources,
        'fact_checks': checks,
        'calculation': calc,
        'seconds': round(time.perf_counter() - start, 3),
        'notes': [
            'Uses saved production parser output, no reparsing or manually manufactured table metadata.',
            'Database is isolated to this validation run.',
            'Calculation explicitly rounds to2decimals because project calculator uses floats.',
        ],
    }
    (run / 'fact-consumer-summary.json').write_text(
        json.dumps(summary, ensure_ascii=False, indent=2)
    )
    print(
        json.dumps({
            'sources': len(sources),
            'facts': [{'id': c['case']['id'], 'result': c['result']} for c in checks],
            'calculation': calc,
            'seconds': summary['seconds'],
        }, ensure_ascii=False),
        flush=True,
    )

    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--pdf-dir',
        type=Path,
        required=True,
        help='Directory containing the two official PDF filenames listed in the manifest',
    )
    parser.add_argument(
        '--output-dir',
        type=Path,
        required=True,
        help='New or empty directory for diagnostics; existing files are never overwritten',
    )
    parser.add_argument(
        '--manifest',
        type=Path,
        default=ROOT / 'tests/fixtures/financial_pdf_benchmark.json',
    )
    parser.add_argument(
        '--verify-facts',
        action='store_true',
        help='Replay parsed paragraphs into a fresh evidence.sqlite and exercise fact registration/calculation',
    )
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text())
    run = args.output_dir.resolve()
    if run.exists() and any(run.iterdir()):
        parser.error('--output-dir must be new or empty')
    run.mkdir(parents=True, exist_ok=True)
    for src in manifest['sources']:
        src['path'] = str((args.pdf_dir / src['filename']).resolve())
        if not Path(src['path']).is_file():
            parser.error('Missing report: ' + src['path'])
    summary = {
        'parser_version': PARSER_VERSION,
        'runtime': {
            'executable': sys.executable,
            'python': platform.python_version(),
            'pdfplumber': importlib.metadata.version('pdfplumber'),
            'pypdf': importlib.metadata.version('pypdf'),
        },
        'source_code_sha256': {
            name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
            for name in [
                'app/ingestion/pdfs.py',
                'app/ingestion/pdf_tables.py',
                'app/ingestion/chunker.py',
            ]
        },
        'sources': [],
        'limitations': [
            'Four manually confirmed facts only; no global table accuracy metric.',
            'Unknown headers/units are conservative degradation, not complete semantic success.',
        ],
    }
    for src in manifest['sources']:
        start = time.perf_counter()
        data = Path(src['path']).read_bytes()
        result = {
            'id': src['id'],
            'source_sha256': hashlib.sha256(data).hexdigest(),
            'expected_physical_pages': src['physical_pages'],
            'status': 'running',
        }
        try:
            if result['source_sha256'] != src['sha256']:
                raise ValueError(
                    'PDF SHA256 does not match the manually verified official report'
                )
            paras = parse_pdf_source(data)
            result['parse_seconds'] = round(time.perf_counter() - start, 3)
            chunk_start = time.perf_counter()
            chunks = build_chunks(paras)
            result['chunk_seconds'] = round(time.perf_counter() - chunk_start, 3)
            tables = {}
            for p in paras:
                for t in p.metadata.get('tables', []):
                    dest = tables.setdefault(t['table_id'], {
                        k: v
                        for k, v in t.items()
                        if k not in ('cells', 'row_indices', 'row_texts')
                    })
                    dest.setdefault('cells', {}).update({
                        c['cell_id']: c for c in t.get('cells', [])
                    })
                    dest.setdefault('row_texts', {}).update(t.get('row_texts', {}))
            pages = sorted({p.page for p in paras})
            result.update(
                status='completed',
                paragraphs=len(paras),
                chunks=len(chunks),
                represented_pages=len(pages),
                missing_pages=sorted(
                    set(range(1, src['physical_pages'] + 1)) - set(pages)
                ),
                unique_tables=len(tables),
                table_status_counts=dict(collections.Counter(
                    t['structure_status'] for t in tables.values()
                )),
                table_geometry_counts=dict(collections.Counter(
                    t['geometry_source'] for t in tables.values()
                )),
                table_unit_counts=dict(collections.Counter(
                    t['unit_status'] for t in tables.values()
                )),
                table_warning_counts=dict(collections.Counter(
                    w for t in tables.values() for w in t.get('warnings', [])
                )),
                document_warnings=(
                    paras[0].metadata.get('document_warnings', []) if paras else []
                ),
                max_chunk_chars=max([len(c.text) for c in chunks], default=0),
                chunk_size_limit_pass=all(len(c.text) <= MAX_CHUNK_CHARS for c in chunks),
                all_paragraph_hashes_match=all(
                    p.metadata.get('content_sha256') == src['sha256'] for p in paras
                ),
                all_chunks_have_physical_page=all(c.page is not None for c in chunks),
                serialized_text_chars=sum(len(p.text) for p in paras),
            )
            checks = []
            for fact in [f for f in manifest['facts'] if f['source_id'] == src['id']]:
                matches = [
                    p for p in paras
                    if p.page == fact['physical_page'] and fact['raw_value'] in p.text
                ]
                tablematches = []
                for t in tables.values():
                    if t['page'] != fact['physical_page']:
                        continue
                    for cell in t['cells'].values():
                        if cell['value_text'] == fact['raw_value']:
                            row_cells = [
                                c for c in t['cells'].values()
                                if c['row'] <= cell['row'] < c['row'] + c.get('rowspan', 1)
                            ]
                            tablematches.append({
                                'table_id': t['table_id'],
                                'structure_status': t['structure_status'],
                                'warnings': t['warnings'],
                                'row': cell['row'],
                                'column': cell['column'],
                                'cell_id': cell['cell_id'],
                                'unit': cell.get('unit'),
                                'unit_status': cell.get('unit_status'),
                                'unit_origin': cell.get('unit_origin'),
                                'table_currency': t.get('currency'),
                                'table_currency_status': t.get('currency_status'),
                                'table_caption': t.get('caption'),
                                'row_label_candidates': [
                                    c['text'] for c in row_cells
                                    if c['column'] < cell['column']
                                ],
                                'associated_headers': [
                                    h['text'] for h in t.get('headers', [])
                                    if h['cell_id'] in cell.get('header_ids', [])
                                ],
                                'value_text': cell['value_text'],
                                'bbox': cell['bbox'],
                            })
                checks.append({
                    'fact_id': fact['id'],
                    'page': fact['physical_page'],
                    'expected_value': fact['raw_value'],
                    'expected_unit': fact['unit'],
                    'value_preserved_on_exact_page': bool(matches),
                    'paragraph_matches': len(matches),
                    'table_cell_matches': tablematches,
                    'matching_chunks': [
                        {
                            'page': c.page,
                            'para_start': c.para_start,
                            'para_end': c.para_end,
                            'char_start': c.char_start,
                            'char_end': c.char_end,
                            'table_structure': c.metadata.get('table_structure'),
                            'text': c.text,
                        }
                        for c in chunks
                        if c.page == fact['physical_page'] and fact['raw_value'] in c.text
                    ][:4],
                })
            result['reference_fact_checks'] = checks
            selected_pages = src['table_pages_checked']
            selected = {
                k: {**v, 'cells': list(v['cells'].values())}
                for k, v in tables.items()
                if v['page'] in selected_pages
            }
            (run / f"{src['id']}-selected-tables.json").write_text(
                json.dumps(selected, ensure_ascii=False, indent=2)
            )
            with gzip.open(
                run / f"{src['id']}-full-output.json.gz", 'wt', encoding='utf-8'
            ) as out:
                json.dump({
                    'paragraphs': [dataclasses.asdict(p) for p in paras],
                    'chunks': [dataclasses.asdict(c) for c in chunks],
                }, out, ensure_ascii=False)
        except Exception as exc:
            result.update(
                status='failed',
                error_type=type(exc).__name__,
                error=str(exc),
                traceback=traceback.format_exc(),
            )
        result['total_seconds'] = round(time.perf_counter() - start, 3)
        summary['sources'].append(result)
        (run / 'summary.json').write_text(
            json.dumps(summary, ensure_ascii=False, indent=2)
        )
        print(
            json.dumps({
                k: v for k, v in result.items()
                if k not in (
                    'reference_fact_checks',
                    'document_warnings',
                    'traceback',
                    'table_warning_counts',
                )
            }, ensure_ascii=False),
            flush=True,
        )
    print('SUMMARY', run / 'summary.json', flush=True)

    if args.verify_facts:
        verify_fact_consumer(run, manifest)
    return 0 if all(
        s['status'] == 'completed'
        and all(f['value_preserved_on_exact_page'] for f in s['reference_fact_checks'])
        for s in summary['sources']
    ) else 1


if __name__ == "__main__":
    raise SystemExit(main())
