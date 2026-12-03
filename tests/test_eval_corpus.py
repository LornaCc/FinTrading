"""Corpus integrity tests use synthetic PDFs and mock HTTP, never models or user data."""
import copy
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from conftest import build_pdf
from evals.corpus import (CorpusError, load_manifest, prepare_corpus,
                          project_path, verify_corpus, verify_pdf)


@pytest.fixture
def corpus(tmp_path):
    body = build_pdf('Synthetic corpus fixture, not financial evidence.')
    doc = {
        'document_id': 'test-report', 'path': 'data/eval-corpus/raw/test-report.pdf',
        'source_url': 'https://static.cninfo.com.cn/finalpage/2025-04-03/1222993920.PDF',
        'sha256': hashlib.sha256(body).hexdigest(), 'bytes': len(body),
        'physical_pages': 1, 'entity': 'Test company', 'security_id': 'test',
        'report_type': 'annual_report', 'report_period': '2024',
        'disclosed_on': None, 'acquired_at': None, 'supersedes': [],
        'format': 'pdf', 'split': 'dev',
        'annotation_provenance': {'status': 'legacy_seed_pending_review',
                                  'method': 'Synthetic test only', 'human_reviewed': False},
    }
    data = {'schema_version': 1, 'documents': [doc]}
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps(data))
    return tmp_path, manifest, data, body


def no_network(*args, **kwargs):
    pytest.fail('offline verification constructed an HTTP client')


def test_missing_pdf_fails_offline_before_constructing_client(corpus, monkeypatch):
    root, manifest, _, _ = corpus
    monkeypatch.setattr(httpx, 'Client', no_network)
    with pytest.raises(CorpusError, match='downloads are disabled'):
        prepare_corpus(manifest, root)


def test_opt_in_download_and_offline_reuse_preserve_bytes_and_acquisition(corpus, monkeypatch):
    root, manifest, data, body = corpus
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, content=body)

    receipt = prepare_corpus(manifest, root, download=True,
                             transport=httpx.MockTransport(respond))
    assert len(calls) == 1 and str(calls[0].url) == data['documents'][0]['source_url']
    assert 'authorization' not in calls[0].headers
    assert receipt['documents'][0]['downloaded'] is True
    assert receipt['model_calls'] == 0
    acquired_at = load_manifest(manifest, root)['documents'][0]['acquired_at']
    assert acquired_at is not None
    before = manifest.read_bytes()
    monkeypatch.setattr(httpx, 'Client', no_network)
    repeated = prepare_corpus(manifest, root, download=True)
    assert repeated['documents'][0]['downloaded'] is False
    assert repeated['documents'][0]['acquired_at'] == acquired_at
    assert manifest.read_bytes() == before
    assert project_path(root, data['documents'][0]['path']).read_bytes() == body


@pytest.mark.parametrize('response_kind', ['wrong_hash', 'html', 'oversized', 'redirect'])
def test_reject_download_before_committing_invalid_bytes(corpus, response_kind):
    root, manifest, data, body = corpus
    if response_kind == 'redirect':
        response = httpx.Response(302, headers={'location': 'https://example.com/elsewhere'})
    else:
        payload = {'wrong_hash': body.replace(b'Synthetic', b'Corrupted'),
                   'html': b'<html>verification required</html>',
                   'oversized': body + b'!'}[response_kind]
        response = httpx.Response(200, content=payload)
    with pytest.raises((CorpusError, httpx.HTTPStatusError)):
        prepare_corpus(manifest, root, download=True,
                       transport=httpx.MockTransport(lambda request: response))
    assert not project_path(root, data['documents'][0]['path']).exists()
    assert json.loads(manifest.read_text())['documents'][0]['acquired_at'] is None


def test_existing_corrupt_file_is_never_replaced_or_downloaded(corpus, monkeypatch):
    root, manifest, data, body = corpus
    path = project_path(root, data['documents'][0]['path'])
    path.parent.mkdir(parents=True)
    damaged = body[:-1] + b'!'
    path.write_bytes(damaged)
    monkeypatch.setattr(httpx, 'Client', no_network)
    with pytest.raises(CorpusError, match='SHA256 mismatch'):
        prepare_corpus(manifest, root, download=True)
    assert path.read_bytes() == damaged


@pytest.mark.parametrize('change', [
    {'path': '../outside.pdf'}, {'path': '/tmp/outside.pdf'},
    {'sha256': 'bad'}, {'bytes': True}, {'physical_pages': 0},
    {'source_url': 'https://example.com/finalpage/2025-04-03/1222993920.PDF'},
    {'source_url': 'https://static.cninfo.com.cn/finalpage/2025-04-03/1222993920.PDF?x=1'},
    {'source_url': 123}, {'split': 'holdout'}, {'acquired_at': '2026-10-21T00:00:00'},
    {'supersedes': ['unknown']},
    {'annotation_provenance': {'human_reviewed': True}},
])
def test_reject_invalid_manifest_before_any_io(corpus, change):
    root, manifest, data, _ = corpus
    data['documents'][0].update(change)
    manifest.write_text(json.dumps(data))
    with pytest.raises(CorpusError):
        load_manifest(manifest, root)


def test_duplicate_document_ids_and_paths_fail(corpus):
    root, manifest, data, _ = corpus
    data['documents'].append(copy.deepcopy(data['documents'][0]))
    manifest.write_text(json.dumps(data))
    with pytest.raises(CorpusError, match='duplicate'):
        load_manifest(manifest, root)


def test_symlink_escape_fails(corpus, tmp_path):
    root, _, _, _ = corpus
    root.joinpath('escape').symlink_to(root.parent, target_is_directory=True)
    with pytest.raises(CorpusError, match='escapes'):
        project_path(root, 'escape/outside.pdf')


def test_page_count_and_pdf_signature_are_independent_checks(corpus):
    _, _, data, body = corpus
    doc = {**data['documents'][0], 'physical_pages': 2}
    with pytest.raises(CorpusError, match='page count'):
        verify_pdf(body, doc)
    html = b'<html>not a PDF even if its hash is registered</html>'
    doc.update(sha256=hashlib.sha256(html).hexdigest(), bytes=len(html))
    with pytest.raises(CorpusError, match='PDF signature'):
        verify_pdf(html, doc)


def test_unknown_acquisition_time_is_not_backfilled_on_local_reuse(corpus, monkeypatch):
    root, manifest, data, body = corpus
    path = project_path(root, data['documents'][0]['path'])
    path.parent.mkdir(parents=True)
    path.write_bytes(body)
    monkeypatch.setattr(httpx, 'Client', no_network)
    receipt = prepare_corpus(manifest, root)
    assert receipt['documents'][0]['acquired_at'] is None
    assert verify_corpus(load_manifest(manifest, root), root)[0]['physical_pages'] == 1


def test_receipt_overwrite_fails_before_network(corpus, monkeypatch):
    from scripts import prepare_eval_corpus as command
    root, _, _, _ = corpus
    output = root / 'existing.json'
    output.write_text('preserve')
    monkeypatch.setattr(command, 'ROOT', root)
    monkeypatch.setattr(httpx, 'Client', no_network)
    with pytest.raises(SystemExit) as error:
        command.main(['--manifest', 'manifest.json', '--download', '--output', 'existing.json'])
    assert error.value.code == 2 and output.read_text() == 'preserve'


def test_cli_validation_is_offline_and_explicitly_not_quality_evaluation(corpus, monkeypatch, capsys):
    from scripts import validate_eval_dataset as command
    root, _, data, body = corpus
    path = project_path(root, data['documents'][0]['path'])
    path.parent.mkdir(parents=True)
    path.write_bytes(body)
    monkeypatch.setattr(command, 'ROOT', root)
    monkeypatch.setattr(httpx, 'Client', no_network)
    assert command.main(['--suite', 'corpus', '--manifest', 'manifest.json']) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['quality_evaluation'] is False
    assert result['network_calls'] == result['model_calls'] == 0


def test_seed_manifest_matches_legacy_raw_file_identity():
    root = Path(__file__).resolve().parents[1]
    manifest = load_manifest(root / 'evals/corpus/manifest.json', root)
    original = json.loads((root / 'tests/fixtures/financial_pdf_benchmark.json').read_text())
    sources = {source['id']: source for source in original['sources']}
    for doc in manifest['documents']:
        source = sources[doc['document_id']]
        assert (doc['sha256'], doc['bytes'], doc['physical_pages'], doc['source_url']) == (
            source['sha256'], source['bytes'], source['physical_pages'], source['official_url'])


def test_explicit_proxy_does_not_enable_environment_proxy_or_redirects(corpus, monkeypatch):
    root, manifest, _, body = corpus
    real_client = httpx.Client
    options = []

    def client(**kwargs):
        options.append(dict(kwargs))
        kwargs.pop('proxy')  # Mock HTTP locally; this test checks configuration propagation.
        return real_client(**kwargs)

    monkeypatch.setattr(httpx, 'Client', client)
    prepare_corpus(manifest, root, download=True, proxy='http://127.0.0.1:12345',
                   transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body)))
    assert options[0]['proxy'] == 'http://127.0.0.1:12345'
    assert options[0]['trust_env'] is options[0]['follow_redirects'] is False


def test_cli_connection_failure_has_nonzero_exit_without_traceback(corpus, monkeypatch, capsys):
    from scripts import prepare_eval_corpus as command
    root, _, _, _ = corpus
    monkeypatch.setattr(command, 'ROOT', root)

    def unavailable(*args, **kwargs):
        raise httpx.ConnectError('offline test')

    monkeypatch.setattr(command, 'prepare_corpus', unavailable)
    with pytest.raises(SystemExit) as error:
        command.main(['--manifest', 'manifest.json', '--download'])
    assert error.value.code == 2
    assert 'Traceback' not in capsys.readouterr().err
