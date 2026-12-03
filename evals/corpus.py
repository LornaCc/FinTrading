"""Validate and materialize byte-pinned evaluation PDFs, without app credentials.

Network access is opt-in and restricted to the official, fixed filing URLs in
the manifest. Existing files are verified, never silently replaced. This is
corpus preparation, not an Agent quality evaluation or a gold-label audit.
"""
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit

import httpx
from pypdf import PdfReader


class CorpusError(ValueError):
    pass


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def project_path(root: Path, relative: str) -> Path:
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
        raise CorpusError('path must be a nonempty project-relative path')
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()) or '..' in Path(relative).parts:
        raise CorpusError('path escapes the project: ' + relative)
    return path


def load_manifest(path: Path, root: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise CorpusError('cannot read corpus manifest: ' + str(error)) from error
    if not isinstance(data, dict) or data.get('schema_version') != 1:
        raise CorpusError('unsupported corpus schema_version')
    docs = data.get('documents')
    if not isinstance(docs, list) or not docs:
        raise CorpusError('documents must be a nonempty list')
    ids, paths = set(), set()
    required = {'document_id', 'path', 'source_url', 'sha256', 'bytes',
                'physical_pages', 'entity', 'security_id', 'report_type',
                'report_period', 'disclosed_on', 'acquired_at', 'supersedes',
                'format', 'split', 'annotation_provenance'}
    for doc in docs:
        if not isinstance(doc, dict) or required - doc.keys():
            raise CorpusError('incomplete document metadata')
        identity = doc['document_id']
        if not isinstance(identity, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]*', identity):
            raise CorpusError('invalid document_id')
        target = project_path(root, doc['path'])
        if identity in ids or target in paths:
            raise CorpusError('duplicate document_id or path')
        ids.add(identity)
        paths.add(target)
        if doc['format'] != 'pdf' or target.suffix.lower() != '.pdf':
            raise CorpusError('this corpus preparer supports PDF only')
        if not isinstance(doc['sha256'], str) or not re.fullmatch(r'[0-9a-f]{64}', doc['sha256']):
            raise CorpusError('invalid raw SHA256')
        for field in ('bytes', 'physical_pages'):
            if type(doc[field]) is not int or doc[field] <= 0:
                raise CorpusError(field + ' must be a positive integer')
        if doc['bytes'] > 50 * 1024 * 1024:
            raise CorpusError('PDF exceeds corpus preparation size limit')
        if not isinstance(doc['source_url'], str):
            raise CorpusError('source_url must be a string')
        url = urlsplit(doc['source_url'])
        if (url.scheme != 'https' or url.netloc != 'static.cninfo.com.cn'
                or url.query or url.fragment
                or not re.fullmatch(r'/finalpage/\d{4}-\d{2}-\d{2}/\d+\.PDF', url.path)):
            raise CorpusError('source_url must be a fixed official CNINFO HTTPS PDF URL')
        for field in ('entity', 'security_id', 'report_type', 'report_period'):
            if not isinstance(doc[field], str) or not doc[field].strip():
                raise CorpusError(field + ' must be a nonempty string')
        for field in ('disclosed_on', 'acquired_at'):
            value = doc[field]
            if value is not None:
                try:
                    parsed = datetime.fromisoformat(value)
                except (TypeError, ValueError) as error:
                    raise CorpusError('invalid ' + field) from error
                if field == 'acquired_at' and parsed.tzinfo is None:
                    raise CorpusError('acquired_at must include a timezone')
        if doc['split'] != 'dev':
            raise CorpusError('these existing seed documents must remain development data')
        provenance = doc['annotation_provenance']
        if (not isinstance(provenance, dict)
                or not isinstance(provenance.get('method'), str)
                or not provenance.get('method')
                or provenance.get('human_reviewed') is not False
                or provenance.get('status') != 'legacy_seed_pending_review'):
            raise CorpusError('seed provenance must preserve its pending, non-human-reviewed status')
    for doc in docs:
        if not isinstance(doc['supersedes'], list) or any(item not in ids for item in doc['supersedes']):
            raise CorpusError('unknown supersedes document')
    return data


def verify_pdf(body: bytes, doc: dict) -> dict:
    digest = hashlib.sha256(body).hexdigest()
    if digest != doc['sha256']:
        raise CorpusError(doc['document_id'] + ': raw SHA256 mismatch')
    if len(body) != doc['bytes'] or not body.startswith(b'%PDF-'):
        raise CorpusError(doc['document_id'] + ': size or PDF signature mismatch')
    try:
        reader = PdfReader(io.BytesIO(body))
        pages = len(reader.pages)
    except Exception as error:
        raise CorpusError(doc['document_id'] + ': unreadable PDF') from error
    if reader.is_encrypted or pages != doc['physical_pages']:
        raise CorpusError(doc['document_id'] + ': encryption or page count mismatch')
    return {'document_id': doc['document_id'], 'path': doc['path'],
            'raw_sha256': digest, 'bytes': len(body), 'physical_pages': pages}


def verify_corpus(manifest: dict, root: Path) -> list[dict]:
    results = []
    for doc in manifest['documents']:
        path = project_path(root, doc['path'])
        if not path.is_file():
            raise CorpusError('missing PDF: ' + doc['path'] + '; use prepare_eval_corpus.py --download')
        if path.stat().st_size != doc['bytes']:
            raise CorpusError(doc['document_id'] + ': file size mismatch')
        results.append(verify_pdf(path.read_bytes(), doc))
    return results


def prepare_corpus(manifest_path: Path, root: Path, *, download=False, proxy=None,
                   transport=None) -> dict:
    manifest = load_manifest(manifest_path, root)
    results = []
    # Even client construction is kept out of the default offline path.
    for doc in manifest['documents']:
        path = project_path(root, doc['path'])
        downloaded = False
        if not path.exists():
            if not download:
                raise CorpusError('missing PDF: ' + doc['path'] + '; downloads are disabled')
            with httpx.Client(timeout=45, trust_env=False, follow_redirects=False, proxy=proxy,
                              transport=transport) as client:
                with client.stream('GET', doc['source_url']) as response:
                    response.raise_for_status()
                    chunks, size = [], 0
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > doc['bytes']:
                            raise CorpusError(doc['document_id'] + ': download exceeds pinned size')
                        chunks.append(chunk)
            body = b''.join(chunks)
            verify_pdf(body, doc)  # Reject HTML, corrupted and revised bytes before committing.
            path.parent.mkdir(parents=True, exist_ok=True)
            # Exclusive creation also prevents clobbering a concurrent preparer.
            with path.open('xb') as output:
                output.write(body)
            downloaded = True
            doc['acquired_at'] = utcnow()
            # Keep acquisition provenance even if a later document fails.
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=manifest_path.parent,
                                             delete=False, suffix='.tmp') as temp:
                json.dump(manifest, temp, ensure_ascii=False, indent=2)
                temp.write('\n')
                temporary = Path(temp.name)
            temporary.replace(manifest_path)
        if path.stat().st_size != doc['bytes']:
            raise CorpusError(doc['document_id'] + ': file size mismatch; existing file was not replaced')
        results.append({**verify_pdf(path.read_bytes(), doc), 'downloaded': downloaded,
                        'acquired_at': doc['acquired_at']})
    return {'kind': 'evaluation_corpus_integrity', 'checked_at': utcnow(),
            'manifest_sha256': hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
            'model_calls': 0, 'documents': results,
            'limitations': ['Byte and page-count verification is not gold-label or answer-quality validation.',
                            'Legacy visual confirmation is not certified human review.']}
