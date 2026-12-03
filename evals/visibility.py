"""Measure evidence in actual sent local-document tool bodies, not stored data.

Gold, assistant assertions, judge prompts and omitted metadata never become
observed evidence. JSON Pointer rereads must resolve a known original payload
in the same job; only document bodies/snippets and displayed table context count.
"""
from collections import Counter, defaultdict, deque
import hashlib
import json

from .graders import evidence_score, normalize


DOCUMENT_TOOLS = {'search_documents', 'read_source', 'read_tool_result'}


def _encoded(value):
    # Keep the production store_result encoding for deterministic handle lookup.
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def _decode(value):
    try:
        return json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return None


def _location(value, chunks, reverse, inherited=None):
    location = dict(inherited or {})
    location.update({key: value[key] for key in ('source_id', 'page', 'chunk_id') if key in value})
    chunk = chunks.get(str(location.get('chunk_id')))
    if not chunk or chunk.get('source_id') not in reverse:
        return None
    if (location.get('source_id', chunk['source_id']) != chunk['source_id'] or
            location.get('page', chunk.get('page')) != chunk.get('page')):
        return None
    return {'source_id': chunk['source_id'], 'page': chunk.get('page'),
            'chunk_id': location['chunk_id']}


def _valid_arguments(name, args, reverse):
    if not isinstance(args, dict):
        return False
    integer = lambda value, lower, upper: type(value) is int and lower <= value <= upper
    if name == 'read_source':
        return (not set(args) - {'source_id', 'chunk_id', 'page', 'context'}
            and isinstance(args.get('source_id'), str) and args['source_id'] in reverse
            and ('chunk_id' not in args or integer(args['chunk_id'], 1, 10**15))
            and ('page' not in args or integer(args['page'], 1, 10**9))
            and integer(args.get('context', 1), 0, 3))
    if name == 'search_documents':
        return (not set(args) - {'source_id', 'query', 'limit'}
            and isinstance(args.get('query'), str) and 0 < len(args['query'].strip()) <= 200
            and ('source_id' not in args or isinstance(args['source_id'], str) and args['source_id'] in reverse)
            and integer(args.get('limit', 8), 1, 20))
    if name == 'read_tool_result':
        return (not set(args) - {'result_id', 'path', 'offset', 'limit'}
            and isinstance(args.get('result_id'), str) and len(args['result_id']) == 32
            and args['result_id'].startswith('TR') and isinstance(args.get('path', ''), str)
            and len(args.get('path', '')) <= 300 and integer(args.get('offset', 0), 0, 10000000)
            and integer(args.get('limit', 10), 1, 20))
    return False


def _table_context(value, location, reverse):
    """Count displayed schema fields only, bound to their own original page."""
    found = []
    for table in value if isinstance(value, list) else []:
        if not isinstance(table, dict) or table.get('page', location['page']) != location['page']:
            continue
        texts = [table[key] for key in ('caption',) if isinstance(table.get(key), str)]
        if isinstance(table.get('unit'), str):
            texts.append('单位：' + table['unit'])
        if isinstance(table.get('currency'), str):
            texts.append('币种：' + table['currency'])
        headers = table.get('headers')
        for header in headers if isinstance(headers, list) else []:
            if (isinstance(header, dict) and header.get('page', location['page']) == location['page']
                    and isinstance(header.get('text'), str)):
                texts.append(header['text'])
        if texts:
            found.append({'document_id': reverse[location['source_id']], 'page': location['page'],
                          'text': '\n'.join(texts)})
    return found


def visible_chunks(value, chunks, reverse, *, inherited=None):
    """Extract known chunk bodies and the displayed presentation schema only."""
    if isinstance(value, list):
        return [item for record in value for item in visible_chunks(record, chunks, reverse, inherited=inherited)]
    if not isinstance(value, dict):
        return []
    # source_location is advisory wire metadata. Only a validated original
    # pointer may supply scalar provenance; it cannot override a chunk identity.
    parent = dict(inherited or {})
    # A nested record cannot replace the document/chunk selected by an original
    # scalar/object pointer. Collection children may introduce their own chunk.
    if any(key in value and parent.get(key) is not None and value[key] != parent[key]
           for key in ('source_id', 'chunk_id')):
        return []
    if parent.get('chunk_id') is not None and 'page' in value and value['page'] != parent.get('page'):
        return []
    inherited = {**parent, **{key: value[key] for key in ('source_id', 'page', 'chunk_id') if key in value}}
    location = _location(value, chunks, reverse, inherited)
    found = []
    if location:
        for key in ('text', 'snippet'):
            if isinstance(value.get(key), str):
                found.append({'document_id': reverse[location['source_id']], 'page': location['page'],
                              'text': value[key]})
        found.extend(_table_context(value.get('table_context'), location, reverse))
    # An allowlist prevents text buried in metadata, handles, gold or arbitrary
    # tool fields from being promoted to a document body.
    for key in ('preview', 'chunks', 'results', 'value'):
        if isinstance(value.get(key), (dict, list)):
            found.extend(visible_chunks(value[key], chunks, reverse, inherited=inherited))
    return found


def _pointer(raw, path, source_tool, chunks, reverse):
    """Resolve only the original tool's body paths, with production index rules."""
    if not isinstance(path, str) or (path and not path.startswith('/')):
        return False, None, None
    parts = path.split('/')[1:] if path else []
    if any('~' in part.replace('~1', '').replace('~0', '') for part in parts):
        return False, None, None
    parts = [part.replace('~1', '/').replace('~0', '~') for part in parts]
    collection = 'chunks' if source_tool == 'read_source' else 'results'
    field = 'text' if source_tool == 'read_source' else 'snippet'
    if not parts:
        return True, raw, None
    if parts[0] != collection or len(parts) > 3:
        return False, None, None
    records = raw.get(collection)
    if not isinstance(records, list):
        return False, None, None
    if len(parts) == 1:
        return True, records, {'source_id': raw.get('source_id')} if source_tool == 'read_source' else None
    if not parts[1].isdigit() or int(parts[1]) >= len(records):
        return False, None, None
    selected = records[int(parts[1])]
    if not isinstance(selected, dict):
        return False, None, None
    parent = {'source_id': raw.get('source_id')} if source_tool == 'read_source' else None
    location = _location(selected, chunks, reverse, parent)
    if not location or (len(parts) == 3 and parts[2] != field):
        return False, None, None
    if len(parts) == 3:
        return isinstance(selected.get(field), str), selected.get(field), location
    return True, selected, location


def _read_targets(arguments, raw, value, chunks, reverse, numbers):
    """Use the actual returned blocks, including context and page-based reads."""
    source = arguments.get('source_id')
    records = raw.get('chunks') if isinstance(raw, dict) and raw.get('ok') is True else None
    if not isinstance(records, list):
        preview = value.get('preview', value)
        records = preview.get('chunks') if isinstance(preview, dict) else None
    if not isinstance(records, list):
        target = chunks.get(str(arguments.get('chunk_id')))
        records = [{'chunk_id': arguments['chunk_id']}] if target else []
    locations = []
    for record in records:
        if not isinstance(record, dict):
            continue
        location = _location(record, chunks, reverse, {'source_id': source})
        if location and location not in locations:
            locations.append(location)
    targets = {}
    for number in numbers:
        places = [location for location in locations
                  if normalize(number) in normalize(chunks[str(location['chunk_id'])].get('text', ''))]
        if places:
            targets[number] = places
    return targets


def _complete_sent_payload(name, value):
    """A visible original response can restore raw observation without metadata."""
    field = 'results' if name == 'search_documents' else 'chunks'
    if (not isinstance(value, dict) or value.get('ok') is not True or
            value.get('context_truncated') or 'preview' in value or 'stored_result' in value or
            not isinstance(value.get(field), list)):
        return False
    if name == 'search_documents':
        return type(value.get('total')) is int and value['total'] == len(value[field])
    return name == 'read_source'


def _stage_score(evidence, expected, observed, available, gold):
    """Missing raw payloads are missing observations, never measured misses."""
    lower_bound = evidence_score(evidence, gold)
    missing = expected - observed
    status = ('complete' if not missing else 'partial' if available else 'unknown') if expected else 'no_successful_calls'
    observation = {'status': status, 'successful_calls': len(expected), 'full_raw_calls': len(observed),
        'available_raw_calls': len(available), 'coverage': len(observed)/len(expected) if expected else None,
        'missing_calls': [{'job_id': job, 'tool_call_id': call} for job, call in sorted(missing)]}
    if missing:
        score = {'recall': None, 'complete': None, 'matched': [], 'applicable': lower_bound['applicable'],
                 'observed_lower_bound': lower_bound}
    else:
        score = lower_bound
    score['observation_status'] = status
    return score, observation


def context_visibility(trace_records, artifact, gold, mapping):
    reverse = {value: key for key, value in mapping.items()}
    chunks = {str(key): value for key, value in artifact['chunks'].items()}
    raw_by_handle, retrieved, returned = {}, [], []
    expected = {'search_documents': set(), 'read_source': set()}
    observed = {'search_documents': set(), 'read_source': set()}
    available = {'search_documents': set(), 'read_source': set()}
    raw_by_call = {}
    event_raw_entries = {}
    explicit_results, summary_calls = {}, set()
    event_results = defaultdict(deque)
    for event_index, event in enumerate(artifact['events']):
        if event.get('phase') != 'tool' or not event.get('detail_json'):
            continue
        detail = _decode(event['detail_json'])
        result = detail.get('result') if isinstance(detail, dict) else None
        name, job = event.get('name'), event.get('job_id')
        if name not in DOCUMENT_TOOLS or str(job).startswith('judge:'):
            continue
        call_id = detail.get('tool_call_id') if isinstance(detail, dict) else None
        if name in expected and isinstance(call_id, str) and detail.get('ok') is True:
            expected[name].add((job, call_id))
        if not isinstance(result, dict):
            if isinstance(call_id, str):
                summary_calls.add((job, call_id))
            continue
        event_key = (job, call_id) if isinstance(call_id, str) else (job, 'event:'+str(event_index))
        if isinstance(call_id, str):
            explicit_results[event_key] = (event_key, result)
        else:
            event_results[(job, name)].append((event_key, result))
        event_raw_entries[event_key] = (name, result)
        if result.get('ok') is not True:
            continue
        if name in {'search_documents', 'read_source'}:
            digest = hashlib.sha256(_encoded(result).encode()).hexdigest()
            handle = 'TR'+hashlib.sha256((job+':'+digest).encode()).hexdigest()[:30]
            raw_by_handle[(job, handle)] = (name, result, digest)

    known_jobs = {record.get('job_id') for record in trace_records} | {event.get('job_id') for event in artifact['events']}
    known_jobs.update(job.get('id') for job in artifact.get('jobs', []) if isinstance(job, dict))
    valid_stored, rejected_stored = 0, 0
    for row in artifact.get('tool_payloads', []):
        if not isinstance(row, dict):
            rejected_stored += 1
            continue
        job, name, payload = row.get('job_id'), row.get('tool_name'), row.get('payload_json')
        raw = _decode(payload)
        if (not isinstance(job, str) or job not in known_jobs or job.startswith('judge:') or
                name not in {'search_documents', 'read_source'} or not isinstance(payload, str) or
                not isinstance(raw, dict) or raw.get('ok') is not True or
                not isinstance(raw.get('chunks' if name == 'read_source' else 'results'), list)):
            rejected_stored += 1
            continue
        digest = hashlib.sha256(payload.encode()).hexdigest()
        handle = 'TR'+hashlib.sha256((job+':'+digest).encode()).hexdigest()[:30]
        if (row.get('sha256') != digest or row.get('result_id') != handle or
                hashlib.sha256(_encoded(raw).encode()).hexdigest() != digest):
            rejected_stored += 1
            continue
        raw_by_handle[(job, handle)] = (name, raw, digest)
        valid_stored += 1

    def record_raw(name, key, raw, *, complete=True):
        if name not in expected or not isinstance(raw, dict) or raw.get('ok') is not True:
            return
        expected[name].add(key)
        if key in observed[name] or key in available[name] and not complete:
            return
        available[name].add(key)
        if complete:
            observed[name].add(key)
            raw_by_call[key] = raw
        if name == 'search_documents':
            for hit in raw.get('results', []):
                if not isinstance(hit, dict):
                    continue
                location = _location(hit, chunks, reverse)
                if location:
                    chunk = chunks[str(location['chunk_id'])]
                    retrieved.append({'document_id': reverse[location['source_id']],
                                      'page': location['page'], 'text': chunk['text']})
        else:
            returned.extend(visible_chunks(raw, chunks, reverse))

    snapshots, first_reads, read_observations, calls = [], [], {}, []
    call_arguments, call_results = {}, {}
    numbers = [fact['value'] for fact in gold.get('financial_facts', [])]
    for record in trace_records:
        if str(record.get('job_id', '')).startswith('judge:'):
            continue
        job = record.get('job_id')
        if record.get('kind') == 'model_response':
            message = record.get('message') or {}
            for call in message.get('tool_calls') or []:
                if not isinstance(call, dict) or not isinstance(call.get('function'), dict):
                    continue
                function = call['function']
                name, arguments = function.get('name'), _decode(function.get('arguments'))
                if not isinstance(name, str) or not isinstance(call.get('id'), str):
                    continue
                key = (job, call.get('id'))
                event_result = explicit_results.pop(key, None)
                if event_result is None and key not in summary_calls and event_results[(job, name)]:
                    event_result = event_results[(job, name)].popleft()
                call_results[key] = event_result[1] if event_result else None
                if event_result:
                    event_raw_entries.pop(event_result[0], None)
                    record_raw(name, key, event_result[1])
                if name not in DOCUMENT_TOOLS or not _valid_arguments(name, arguments, reverse):
                    continue
                call_arguments[key] = (name, arguments)
                calls.append((name, arguments, job))
        if record.get('kind') != 'model_request':
            continue
        visible, read_visible = [], []
        messages = record['payload'].get('messages', [])
        for message in messages:
            if message.get('role') != 'tool':
                continue
            key = (job, message.get('tool_call_id'))
            if key not in call_arguments:
                continue
            name, arguments = call_arguments[key]
            value = _decode(message.get('content'))
            if not isinstance(value, dict) or value.get('ok') is not True:
                continue
            if name in expected:
                expected[name].add(key)
                if _complete_sent_payload(name, value):
                    record_raw(name, key, value)
                else:
                    stored = value.get('stored_result')
                    handle = stored.get('result_id') if isinstance(stored, dict) else None
                    origin = raw_by_handle.get((job, handle)) if isinstance(handle, str) else None
                    if (origin and origin[0] == name and
                            ('sha256' not in stored or stored['sha256'] == origin[2])):
                        record_raw(name, key, origin[1])
                    elif name == 'search_documents':
                        preview = value.get('preview', value)
                        if isinstance(preview, dict) and isinstance(preview.get('results'), list):
                            record_raw(name, key, {'ok': True, 'results': preview['results']}, complete=False)
            body = []
            if name == 'read_tool_result':
                handle = arguments.get('result_id')
                origin = raw_by_handle.get((job, handle)) if isinstance(handle, str) else None
                if not origin:
                    continue
                source_tool, raw, digest = origin
                path = arguments.get('path', '')
                if (value.get('result_id') != handle or value.get('path') != path or
                        value.get('source_tool') != source_tool or value.get('sha256') != digest):
                    continue
                allowed, selected, location = _pointer(raw, path, source_tool, chunks, reverse)
                if not allowed:
                    continue
                actual = value.get('value')
                if isinstance(selected, str) and isinstance(actual, str):
                    # Actual string reads may be a page of the original body.
                    if actual in selected:
                        body = visible_chunks({'text': actual}, chunks, reverse, inherited=location)
                elif isinstance(selected, (dict, list)):
                    body = visible_chunks(actual, chunks, reverse, inherited=location)
            else:
                body = visible_chunks(value, chunks, reverse)
            visible.extend(body)
            if name in {'read_source', 'read_tool_result'}:
                read_visible.extend(body)
            if name == 'read_source':
                previous = read_observations.get(key)
                if previous is not None:
                    if body and previous['request_id_first_visible'] is None:
                        previous['request_id_first_visible'] = record.get('request_id')
                    continue
                targets = _read_targets(arguments, raw_by_call.get(key, call_results.get(key)), value, chunks, reverse, numbers)
                shown = [number for number, locations in targets.items() if any(
                    normalize(number) in normalize(item['text']) and
                    item['document_id'] == reverse[location['source_id']] and item['page'] == location['page']
                    for location in locations for item in body)]
                observation = {'job_id': job, 'tool_call_id': message.get('tool_call_id'),
                    'request_id_first_sent': record.get('request_id'),
                    'request_id_first_visible': record.get('request_id') if body else None,
                    'arguments': arguments, 'target_values': list(targets), 'target_values_visible': shown,
                    'all_target_values_visible': len(shown) == len(targets) if targets else None,
                    'visible_evidence': evidence_score(body, gold),
                    'observation': 'first successful read_source result actually sent to model; later requests do not revise it'}
                read_observations[key] = observation
                first_reads.append(observation)
        snapshots.append({'request_id': record.get('request_id'), 'job_id': job,
            'visible_evidence': evidence_score(visible, gold),
            'visible_read_evidence': evidence_score(read_visible, gold),
            'tool_body_characters': sum(len(message.get('content') or '') for message in messages
                                       if message.get('role') == 'tool')})

    def repetitions(name):
        keys = [json.dumps({'job_id': job, 'arguments': args}, sort_keys=True)
                for tool, args, job in calls if tool == name]
        targets = []
        for tool, args, job in calls:
            if tool != name:
                continue
            if name == 'read_source':
                locator = ('chunk_id', args['chunk_id']) if 'chunk_id' in args else ('page', args.get('page'))
                targets.append((job, args['source_id'], *locator))
            else:
                targets.append((job, args['result_id'], args.get('path', ''), args.get('offset', 0)))
        return {'calls': len(keys), 'exact_repeats': sum(count-1 for count in Counter(keys).values()),
                'same_target_repeats': sum(count-1 for count in Counter(targets).values())}

    applicable = [item for item in snapshots if item['visible_evidence']['applicable']]
    best = max(applicable, key=lambda item: (item['visible_evidence']['complete'],
        item['visible_evidence']['recall']))['visible_evidence'] if applicable else evidence_score([], gold)
    target_reads = [item for item in first_reads if item['target_values']]
    # A full event can exist even when no subsequent request was sent. Include
    # it once while preserving summary-only events as explicitly unobserved.
    for key, (name, raw) in event_raw_entries.items():
        record_raw(name, key, raw)
    search_score, search_observation = _stage_score(retrieved, expected['search_documents'],
        observed['search_documents'], available['search_documents'], gold)
    read_score, read_observation = _stage_score(returned, expected['read_source'],
        observed['read_source'], available['read_source'], gold)
    return {'scope': 'actual successful non-judge local-document tool bodies; lexical anchors with verified chunk/document/page binding',
        'search_hit_full_chunk_evidence': search_score,
        'read_source_raw_return_evidence': read_score,
        'observability': {'search_documents': search_observation, 'read_source': read_observation,
            'stored_payloads': {'provided': 'tool_payloads' in artifact, 'valid_rows': valid_stored,
                               'rejected_rows': rejected_stored},
            'missing_raw_policy': 'partial/unknown raw-stage scores are unscored; observed evidence is a lower bound'},
        'actual_context_best_snapshot': best,
        'actual_context_final_snapshot': snapshots[-1]['visible_evidence'] if snapshots else evidence_score([], gold),
        'first_target_read': target_reads[0] if target_reads else None,
        'read_source': repetitions('read_source'), 'read_tool_result': repetitions('read_tool_result'),
        'repeat_definition': 'same job and source/chunk or source/page ignoring context; result rereads '
                             'use handle/path/offset so normal offset pagination is distinct',
        'read_observations': first_reads, 'requests': snapshots,
        'unattributed_tool_text_policy': 'excluded, never assumed supported',
        'model_calls_added': 0}
