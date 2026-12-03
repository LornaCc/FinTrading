"""Durable campaign budget with per-phase quotas and protected completion slots.

One owner holds an exclusive process/file lock for the ledger's lifetime. Child
threads share that owner through phase-bound proxies. Reservations are fsynced
before reserve() returns, so callers must reserve before every HTTP attempt.
Only a payload SHA-256 is retained; request/response content is never persisted.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import copy
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time

from .adapter import ModelDeadlineExceeded
from .budget import ModelBudgetExceeded


PHASE_QUOTAS = {'main': 3, 'research': 18, 'report_repair': 3,
                'semantic_review': 1, 'final_reply': 4, 'judge': 1}
PROTECTED_INPUT_TOKENS = {'final_reply': 65536, 'judge': 16384}
HARD_LIMITS = {'max_requests': 30, 'max_input_tokens': 1000000,
               'max_output_tokens': 100000, 'output_per_request': 4096}
_OVERRIDES = ContextVar('persistent_model_budget_phases', default=None)


class PersistentBudgetError(ModelBudgetExceeded):
    pass


class BudgetLedgerLocked(PersistentBudgetError):
    pass


def _utc(epoch=None):
    return datetime.fromtimestamp(time.time() if epoch is None else epoch,
                                  timezone.utc).isoformat(timespec='milliseconds')


def _integer(value, *, positive=False):
    return type(value) is int and value >= (1 if positive else 0)


class PersistentModelBudget:
    def __init__(self, *, campaign_id, ledger_path, max_requests=30,
                 max_input_tokens=1000000, max_output_tokens=100000,
                 output_per_request=4096, seconds=1800, on_change=None,
                 phase_quotas=None, protected_input_tokens=None):
        if (not isinstance(campaign_id, str) or not campaign_id or len(campaign_id) > 100
                or any(char not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-' for char in campaign_id)):
            raise ValueError('campaign_id must be a fixed non-secret identifier')
        limits = dict(max_requests=max_requests, max_input_tokens=max_input_tokens,
                      max_output_tokens=max_output_tokens, output_per_request=output_per_request)
        if any(not _integer(value, positive=True) or value > HARD_LIMITS[key]
               for key, value in limits.items()):
            raise ValueError('campaign limits must be positive and cannot exceed 30 requests / 1M input / 100K output / 4096 per request')
        if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                or not math.isfinite(seconds) or seconds <= 0):
            raise ValueError('budget seconds must be positive and finite')
        quotas = dict(PHASE_QUOTAS if phase_quotas is None else phase_quotas)
        if (set(quotas) - set(PHASE_QUOTAS) or any(not _integer(value) for value in quotas.values())
                or sum(quotas.values()) > max_requests):
            raise ValueError('phase quotas must be known nonnegative request caps within the global cap')
        quotas = {name: quotas.get(name, 0) for name in PHASE_QUOTAS}
        reserved = dict(PROTECTED_INPUT_TOKENS if protected_input_tokens is None else protected_input_tokens)
        if set(reserved) - {'final_reply', 'judge'} or any(not _integer(value) for value in reserved.values()):
            raise ValueError('protected input reserves may specify only final_reply and judge')
        reserved = {name: reserved.get(name, 0) if quotas[name] else 0 for name in ('final_reply', 'judge')}
        if (sum(reserved.values()) > max_input_tokens
                or sum(quotas[name] * output_per_request for name in reserved) > max_output_tokens):
            raise ValueError('protected completion token reserves exceed global limits')
        self.campaign_id = campaign_id
        self.ledger_path = Path(ledger_path).expanduser().resolve()
        self._limits, self._quotas, self._protected_inputs = limits, quotas, reserved
        self.on_change = on_change
        self._lock, self._owner_pid = threading.RLock(), os.getpid()
        self._closed, self._persistence_failed, self._file = False, False, None
        self._phase_key = str(self.ledger_path)
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = Path(str(self.ledger_path) + '.lock')
        self._file = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(self._file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError) as error:
                raise BudgetLedgerLocked('campaign ledger is already owned by another budget instance or process') from error
            if self.ledger_path.exists():
                self._load()
                recovered = False
                for record in self._state['records']:
                    if record['status'] == 'reserved':
                        record.update(status='unknown', recovered_at=_utc(),
                                      recovery_reason='restart_with_unsettled_reservation')
                        self._event('recovered_unknown', record)
                        recovered = True
                if recovered:
                    self._persist()
            else:
                started = time.time()
                self._state = {'schema_version': 1, 'campaign_id': campaign_id,
                    'limits': limits, 'phase_quotas': quotas, 'protected_input_tokens': reserved,
                    'created_at': _utc(started), 'created_at_epoch': started,
                    'deadline_epoch': started + seconds, 'deadline_utc': _utc(started + seconds),
                    'cancelled': False, 'breached': False, 'records': [], 'events': [], 'revision': 0}
                self._persist()
            self._deadline = time.monotonic() + max(0, self._state['deadline_epoch'] - time.time())
        except BaseException:
            self.close()
            raise

    @property
    def limits(self):
        return dict(self._limits)

    @property
    def phase_quotas(self):
        return dict(self._quotas)

    @property
    def deadline(self):
        """Monotonic deadline for adapter compatibility, derived from saved UTC."""
        return self._deadline

    def _owner(self):
        if self._owner_pid != os.getpid():
            raise PersistentBudgetError('budget owner cannot be reused after fork')
        if self._closed:
            raise PersistentBudgetError('campaign ledger owner is closed')
        if self._persistence_failed:
            raise PersistentBudgetError('ledger persistence failed; no further model requests are permitted')

    def _load(self):
        try:
            state = json.loads(self.ledger_path.read_text())
            if (state['schema_version'] != 1 or state['campaign_id'] != self.campaign_id
                    or state['limits'] != self._limits or state['phase_quotas'] != self._quotas
                    or state['protected_input_tokens'] != self._protected_inputs
                    or type(state['cancelled']) is not bool or type(state['breached']) is not bool
                    or not isinstance(state['records'], list) or not isinstance(state['events'], list)
                    or not _integer(state['revision']) or len(state['records']) > self._limits['max_requests']):
                raise ValueError('ledger identity, limits or state are invalid')
            for key in ('created_at_epoch', 'deadline_epoch'):
                if type(state[key]) not in (int, float) or not math.isfinite(state[key]):
                    raise ValueError('invalid saved deadline')
            if state['deadline_epoch'] < state['created_at_epoch']:
                raise ValueError('invalid saved deadline order')
            counts = {name: 0 for name in self._quotas}
            for index, record in enumerate(state['records']):
                if (record['request_id'] != index or record['attempt_ticket'] != f'{self.campaign_id}:{index}'
                        or record['phase'] not in counts or record['status'] not in {'reserved', 'known', 'unknown'}
                        or len(record['payload_sha256']) != 64
                        or any(not _integer(record[key]) for key in
                               ('input_reserved', 'output_reserved', 'input_charged', 'output_charged'))
                        or not 0 < record['output_reserved'] <= self._limits['output_per_request']):
                    raise ValueError('invalid reservation record')
                if record['status'] != 'known':
                    if (record['input_charged'] != record['input_reserved']
                            or record['output_charged'] != record['output_reserved']):
                        raise ValueError('unknown request cannot release a reservation')
                elif any(not _integer(record[key]) for key in ('prompt_tokens', 'completion_tokens')):
                    raise ValueError('invalid known usage')
                elif (record['input_charged'] != record['prompt_tokens']
                      or record['output_charged'] != record['completion_tokens']
                      or ((record['prompt_tokens'] > record['input_reserved']
                           or record['completion_tokens'] > record['output_reserved']) and not state['breached'])):
                    raise ValueError('known usage and charges do not agree')
                counts[record['phase']] += 1
            if any(counts[name] > self._quotas[name] for name in counts):
                raise ValueError('phase cap exceeded in saved ledger')
            self._state = state
        except (KeyError, TypeError, ValueError, OSError) as error:
            raise PersistentBudgetError('saved ledger is invalid or does not match this campaign; it was not reset') from error

    def _event(self, kind, record=None):
        event = {'kind': kind, 'utc': _utc()}
        if record is not None:
            event.update(request_id=record['request_id'], attempt_ticket=record['attempt_ticket'],
                         phase=record['phase'], job_id=record['job_id'], status=record['status'],
                         input_charged=record['input_charged'], output_charged=record['output_charged'])
        self._state['events'].append(event)

    def _persist(self):
        """Return only after the state and directory entry are durably committed."""
        self._state['revision'] += 1
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.ledger_path.parent,
                    prefix=self.ledger_path.name + '.', suffix='.tmp', delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(self._state, stream, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.ledger_path)
            temporary = None
            directory = os.open(self.ledger_path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except (OSError, ValueError, TypeError) as error:
            self._persistence_failed = True
            raise PersistentBudgetError('campaign ledger could not be fsynced; request must not be sent') from error
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        if self.on_change:
            self.on_change(self._snapshot())

    def check(self):
        with self._lock:
            self._owner()
            if self._state['cancelled']:
                raise ModelBudgetExceeded('shared model budget cancelled')
            if self._state['breached']:
                raise ModelBudgetExceeded('provider usage exceeded reserved model budget')
            if time.time() >= self._state['deadline_epoch'] or time.monotonic() >= self._deadline:
                raise ModelDeadlineExceeded('shared model budget deadline exceeded')

    def _phase(self, default):
        return (_OVERRIDES.get() or {}).get(self._phase_key, default)

    def _validate_phase(self, name):
        if name not in self._quotas:
            raise ValueError('unknown model budget phase')
        return name

    @contextmanager
    def phase(self, name):
        self._validate_phase(name)
        context = dict(_OVERRIDES.get() or {})
        context[self._phase_key] = name
        token = _OVERRIDES.set(context)
        try:
            yield self.bind_phase(name)
        finally:
            _OVERRIDES.reset(token)

    def bind_phase(self, name):
        return _BoundBudget(self, self._validate_phase(name))

    def _totals(self):
        totals = {name: {'requests': 0, 'input_charged': 0, 'output_charged': 0,
                         'unknown_requests': 0} for name in self._quotas}
        for record in self._state['records']:
            phase = totals[record['phase']]
            phase['requests'] += 1
            phase['input_charged'] += record['input_charged']
            phase['output_charged'] += record['output_charged']
            phase['unknown_requests'] += record['status'] in {'reserved', 'unknown'}
        return totals

    def _protected_remaining(self, totals):
        inputs = outputs = 0
        for name, protected in self._protected_inputs.items():
            remaining = self._quotas[name] - totals[name]['requests']
            if remaining > 0:
                inputs += max(0, protected - totals[name]['input_charged'])
                outputs += remaining * self._limits['output_per_request']
        return inputs, outputs

    def _snapshot(self):
        totals = self._totals()
        for name, item in totals.items():
            item.update(max_requests=self._quotas[name], remaining_requests=self._quotas[name] - item['requests'])
        protected_input, protected_output = self._protected_remaining(totals)
        return {**copy.deepcopy(self._state), 'limits': self.limits,
            'requests': len(self._state['records']),
            'input_charged': sum(item['input_charged'] for item in totals.values()),
            'output_charged': sum(item['output_charged'] for item in totals.values()),
            'unknown_requests': sum(item['unknown_requests'] for item in totals.values()),
            'input_estimation': 'utf8_json_bytes_plus_message_framing_margin_v1',
            'phase_totals': totals, 'protected_input_remaining': protected_input,
            'protected_output_remaining': protected_output}

    def snapshot(self):
        with self._lock:
            return self._snapshot()

    def authorize_continuation(self, *, authorization_id, reason, seconds,
                               phase_quotas):
        """Record an explicitly authorized work window; never reset usage.

        The caller must have a new human instruction authorizing continued
        experiments. Restarting a process does not invoke this operation. Caps,
        prior tickets, charges and stop flags remain binding. Reusing the same
        authorization is idempotent and cannot extend the deadline again.
        """
        if (not isinstance(authorization_id, str) or not authorization_id
                or len(authorization_id) > 100
                or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-'
                       for c in authorization_id)):
            raise ValueError('a fixed non-secret authorization identifier is required')
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            raise ValueError('a concise non-secret human authorization reason is required')
        if (type(seconds) not in (int, float) or not math.isfinite(seconds)
                or not 0 < seconds <= 1800):
            raise ValueError('an authorized continuation may last at most 1800 seconds')
        quotas = dict(phase_quotas)
        if (set(quotas) - set(PHASE_QUOTAS)
                or any(not _integer(value) for value in quotas.values())
                or sum(quotas.values()) > self._limits['max_requests']):
            raise ValueError('continuation quotas must remain within the original global request cap')
        quotas = {name: quotas.get(name, 0) for name in PHASE_QUOTAS}
        arguments = {'authorization_id': authorization_id, 'reason': reason,
                     'seconds': seconds, 'phase_quotas': quotas}
        with self._lock:
            self._owner()
            for event in self._state['events']:
                if (event['kind'] == 'authorized_continuation'
                        and event['authorization_id'] == authorization_id):
                    if event['authorization'] != arguments:
                        raise PersistentBudgetError('authorization identifier was already used with different arguments')
                    return self._snapshot()
            if self._state['cancelled'] or self._state['breached']:
                raise PersistentBudgetError('continuation cannot override cancellation or a provider budget breach')
            if any(r['status'] == 'reserved' for r in self._state['records']):
                raise PersistentBudgetError('settle outstanding reservations before authorizing continuation')
            totals = self._totals()
            if len(self._state['records']) >= self._limits['max_requests']:
                raise PersistentBudgetError('the original global request budget is exhausted')
            if any(totals[name]['requests'] > quotas[name] for name in quotas):
                raise PersistentBudgetError('continuation cannot move or erase already charged phase requests')
            protected_output = sum(max(0, quotas[name] - totals[name]['requests'])
                                   * self._limits['output_per_request']
                                   for name in self._protected_inputs)
            protected_input = sum(max(0, self._protected_inputs[name] - totals[name]['input_charged'])
                                  for name in self._protected_inputs
                                  if quotas[name] > totals[name]['requests'])
            if (sum(t['output_charged'] for t in totals.values()) + protected_output > self._limits['max_output_tokens']
                    or sum(t['input_charged'] for t in totals.values()) + protected_input > self._limits['max_input_tokens']):
                raise PersistentBudgetError('continuation completion reserves exceed the original token limits')
            prior_sha = hashlib.sha256(self.ledger_path.read_bytes()).hexdigest()
            deadline = time.time() + seconds
            event = {'kind': 'authorized_continuation', 'utc': _utc(),
                     'authorization_id': authorization_id, 'authorization': arguments,
                     'previous_ledger_sha256': prior_sha,
                     'previous_revision': self._state['revision'],
                     'previous_deadline_epoch': self._state['deadline_epoch'],
                     'previous_phase_quotas': dict(self._quotas),
                     'preserved_requests': len(self._state['records']),
                     'preserved_input_charged': sum(t['input_charged'] for t in totals.values()),
                     'preserved_output_charged': sum(t['output_charged'] for t in totals.values()),
                     'new_deadline_epoch': deadline}
            self._quotas = quotas
            self._protected_inputs = {name: value if quotas[name] else 0
                                      for name, value in self._protected_inputs.items()}
            self._state.update(phase_quotas=dict(quotas), deadline_epoch=deadline,
                               deadline_utc=_utc(deadline),
                               protected_input_tokens=dict(self._protected_inputs))
            self._deadline = time.monotonic() + seconds
            self._state['events'].append(event)
            self._persist()
            return self._snapshot()

    def reserve(self, payload, *, job_id=None):
        return self._reserve(payload, job_id=job_id, default_phase='main')

    def _reserve(self, payload, *, job_id, default_phase):
        if not isinstance(payload, dict):
            raise ModelBudgetExceeded('model payload must be an object')
        if job_id is not None and (not isinstance(job_id, str) or len(job_id) > 200):
            raise ModelBudgetExceeded('invalid model job identifier')
        try:
            messages = payload.get('messages', [])
            if not isinstance(messages, list):
                raise ValueError('messages must be an array')
            serialized = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
        except (TypeError, ValueError, OverflowError) as error:
            raise ModelBudgetExceeded('model payload cannot be safely budgeted') from error
        estimate = len(serialized) + 1024 + 64 * len(messages)
        output = payload.get('max_tokens')
        if type(output) is not int or not 0 < output <= self._limits['output_per_request']:
            raise ModelBudgetExceeded('request has no supported bounded max_tokens')
        with self._lock:
            self.check()
            name = self._phase(default_phase)
            totals = self._totals()
            current = totals[name]
            if current['requests'] >= self._quotas[name]:
                raise ModelBudgetExceeded('model phase request budget exhausted before sending: ' + name)
            current['requests'] += 1
            current['input_charged'] += estimate
            current['output_charged'] += output
            future_inputs, future_outputs = self._protected_remaining(totals)
            if (len(self._state['records']) >= self._limits['max_requests']
                    or sum(item['input_charged'] for item in totals.values()) + future_inputs > self._limits['max_input_tokens']
                    or sum(item['output_charged'] for item in totals.values()) + future_outputs > self._limits['max_output_tokens']):
                raise ModelBudgetExceeded('shared request/token budget exhausted or completion reserves protected before sending')
            ticket = len(self._state['records'])
            record = {'request_id': ticket, 'attempt_ticket': f'{self.campaign_id}:{ticket}',
                'job_id': job_id, 'phase': name, 'status': 'reserved', 'reserved_at': _utc(),
                'payload_sha256': hashlib.sha256(serialized).hexdigest(),
                'input_reserved': estimate, 'output_reserved': output,
                'input_charged': estimate, 'output_charged': output,
                'prompt_tokens': None, 'completion_tokens': None}
            self._state['records'].append(record)
            self._event('reserved', record)
            self._persist()
            return ticket

    def _record(self, ticket):
        self._owner()
        if type(ticket) is not int or not 0 <= ticket < len(self._state['records']):
            raise ModelBudgetExceeded('unknown model reservation ticket')
        return self._state['records'][ticket]

    def settle(self, ticket, usage):
        with self._lock:
            record = self._record(ticket)
            if record['status'] != 'reserved':
                raise ModelBudgetExceeded('model reservation already settled')
            known = isinstance(usage, dict) and all(_integer(usage.get(key)) for key in ('prompt_tokens', 'completion_tokens'))
            if known:
                inp, out = usage['prompt_tokens'], usage['completion_tokens']
                record.update(status='known', prompt_tokens=inp, completion_tokens=out,
                              input_charged=inp, output_charged=out)
                self._state['breached'] |= inp > record['input_reserved'] or out > record['output_reserved']
            else:
                record['status'] = 'unknown'
            record['settled_at'] = _utc()
            self._event('settled_' + record['status'], record)
            self._persist()

    def unknown(self, ticket):
        with self._lock:
            record = self._record(ticket)
            if record['status'] == 'reserved':
                record.update(status='unknown', settled_at=_utc())
                self._event('settled_unknown', record)
                self._persist()

    def cancel(self):
        with self._lock:
            self._owner()
            self._state.update(cancelled=True, cancelled_at=_utc())
            self._event('cancelled')
            self._persist()

    def close(self):
        with self._lock:
            if self._file is not None:
                if self._owner_pid == os.getpid():
                    fcntl.flock(self._file, fcntl.LOCK_UN)
                os.close(self._file)
                self._file = None
            self._closed = True

    def __enter__(self):
        self._owner()
        return self

    def __exit__(self, *_):
        self.close()

    def __del__(self):
        if hasattr(self, '_lock'):
            self.close()


class _BoundBudget:
    def __init__(self, owner, name):
        self._owner, self.name = owner, name

    def reserve(self, payload, *, job_id=None):
        return self._owner._reserve(payload, job_id=job_id, default_phase=self.name)

    def __getattr__(self, name):
        return getattr(self._owner, name)


PersistentSharedModelBudget = PersistentModelBudget
