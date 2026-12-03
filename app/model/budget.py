"""Thread-safe, pre-request shared model budget with conservative unknown usage."""
import json
import math
import threading
import time
from .adapter import ModelError, ModelDeadlineExceeded


class ModelBudgetExceeded(ModelError):
    pass


class SharedModelBudget:
    def __init__(self, *, max_requests, max_input_tokens, max_output_tokens,
                 output_per_request, seconds, on_change=None):
        for value in (max_requests, max_input_tokens, max_output_tokens, output_per_request):
            if type(value) is not int or value <= 0:
                raise ValueError('budget limits must be positive integers')
        if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError('budget seconds must be positive and finite')
        self.limits = dict(max_requests=max_requests, max_input_tokens=max_input_tokens,
                           max_output_tokens=max_output_tokens, output_per_request=output_per_request)
        self.deadline = time.monotonic() + seconds
        self.on_change = on_change
        self._lock = threading.RLock()
        self._records = []
        self._cancelled = False
        self._breached = False

    def check(self):
        with self._lock:
            if self._cancelled:
                raise ModelBudgetExceeded('shared model budget cancelled')
            if self._breached:
                raise ModelBudgetExceeded('provider usage exceeded reserved model budget')
            if time.monotonic() >= self.deadline:
                raise ModelDeadlineExceeded('shared model budget deadline exceeded')

    def _snapshot(self):
        return {'limits': dict(self.limits), 'cancelled': self._cancelled,
                'breached': self._breached, 'requests': len(self._records),
                'input_charged': sum(item['input_charged'] for item in self._records),
                'output_charged': sum(item['output_charged'] for item in self._records),
                'unknown_requests': sum(item['status'] in {'reserved', 'unknown'} for item in self._records),
                'input_estimation': 'utf8_json_bytes_plus_message_framing_margin_v1',
                'records': [dict(item) for item in self._records]}

    def snapshot(self):
        with self._lock:
            return self._snapshot()

    def _changed(self):
        if self.on_change:
            self.on_change(self._snapshot())

    def reserve(self, payload, *, job_id=None):
        encoded = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        estimate = len(encoded) + 1024 + 64 * len(payload.get('messages', []))
        output = payload.get('max_tokens')
        if type(output) is not int or not 0 < output <= self.limits['output_per_request']:
            raise ModelBudgetExceeded('request has no supported bounded max_tokens')
        with self._lock:
            self.check()
            current = self._snapshot()
            if (len(self._records) >= self.limits['max_requests']
                    or current['input_charged'] + estimate > self.limits['max_input_tokens']
                    or current['output_charged'] + output > self.limits['max_output_tokens']):
                raise ModelBudgetExceeded('shared model request/token budget exhausted before sending')
            ticket = len(self._records)
            self._records.append({'request_id': ticket, 'job_id': job_id, 'status': 'reserved',
                                  'input_reserved': estimate, 'output_reserved': output,
                                  'input_charged': estimate, 'output_charged': output,
                                  'prompt_tokens': None, 'completion_tokens': None})
            self._changed()
            return ticket

    def settle(self, ticket, usage):
        with self._lock:
            record = self._records[ticket]
            if record['status'] != 'reserved':
                raise ModelBudgetExceeded('model reservation already settled')
            known = isinstance(usage, dict) and all(type(usage.get(key)) is int and usage[key] >= 0
                                                     for key in ('prompt_tokens', 'completion_tokens'))
            if known:
                inp, out = usage['prompt_tokens'], usage['completion_tokens']
                record.update(status='known', prompt_tokens=inp, completion_tokens=out,
                              input_charged=inp, output_charged=out)
                self._breached = self._breached or inp > record['input_reserved'] or out > record['output_reserved']
            else:
                record['status'] = 'unknown'
            self._changed()

    def unknown(self, ticket):
        with self._lock:
            if self._records[ticket]['status'] == 'reserved':
                self._records[ticket]['status'] = 'unknown'
                self._changed()

    def cancel(self):
        with self._lock:
            self._cancelled = True
            self._changed()
