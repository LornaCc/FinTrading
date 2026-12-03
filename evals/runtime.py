"""Explicit per-job frozen dependencies, sharing a budget and public trace."""
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
from pathlib import Path
import threading
import time

from app.business_clock import business_time
from app.model.adapter import build_adapter
from app.providers import ProviderError
from .network import model_network


def atomic_json(path, value):
    path = Path(path)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


class PublicTrace:
    def __init__(self, path, secrets=()):
        self.path = Path(path)
        self.secrets = tuple(value for value in secrets if value)
        self.lock = threading.RLock()

    def clean(self, value):
        if isinstance(value, dict):
            return {key: self.clean(item) for key, item in value.items()
                    if key not in {'reasoning_content', 'reasoning', 'api_key', 'Authorization'}}
        if isinstance(value, list):
            return [self.clean(item) for item in value]
        if isinstance(value, str):
            for secret in self.secrets:
                value = value.replace(secret, '[REDACTED]')
        return value

    def __call__(self, kind, value):
        with self.lock:
            with self.path.open('a', encoding='utf-8') as handle:
                handle.write(json.dumps({'kind': kind, 'monotonic': time.monotonic(),
                                         **self.clean(value)}, ensure_ascii=False) + '\n')


class EmptyFrozenRegistry:
    def capabilities(self):
        return [{'provider': 'frozen_materials_only', 'available': False, 'tools': [], 'markets': []}]

    def has_capability(self, name):
        return False


class EmptyFrozenMarket:
    def capability(self):
        return {'provider': 'frozen_market_unavailable', 'available': False, 'tools': []}


@dataclass
class FrozenRuntime:
    job_id: str
    business_time: str
    budget: object
    trace: object
    root: Path
    documents: dict = field(default_factory=dict)
    parent_id: str | None = None
    adapter_factory: object = None
    registry_factory: object = None
    market_factory: object = None
    children: dict = field(default_factory=dict)
    lock: object = field(default_factory=threading.RLock)
    phase: str = 'main'

    def __post_init__(self):
        moment = datetime.fromisoformat(self.business_time)
        if moment.tzinfo is None:
            raise ValueError('frozen business time requires timezone')

    def check(self):
        self.budget.check()

    def child(self, job_id):
        self.trace('child_created', {'job_id': job_id, 'parent_id': self.job_id})
        return FrozenRuntime(job_id, self.business_time, self.budget, self.trace,
            self.root, self.documents, self.job_id, self.adapter_factory,
            self.registry_factory, self.market_factory, self.children, self.lock, phase='research')

    def track_child(self, job_id, thread):
        with self.lock:
            self.children[job_id] = thread

    def wait_children(self, deadline):
        while True:
            self.check()
            with self.lock:
                running = [thread for thread in self.children.values() if thread.is_alive()]
            if not running:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError('child research exceeded case deadline')
            running[0].join(timeout=min(.25, max(0, deadline - time.monotonic())))

    def make_adapter(self, settings, on_attempt):
        self.check()
        if self.adapter_factory is not None:
            return self.adapter_factory(self, settings, on_attempt)
        endpoint = settings.model_api_base.rstrip('/') + '/chat/completions'
        phase = 'judge' if self.job_id.startswith('judge:') else ('research' if self.parent_id else self.phase)
        adapter_budget = self.budget.bind_phase(phase) if hasattr(self.budget, 'bind_phase') else self.budget
        return build_adapter(settings, on_attempt, budget=adapter_budget, trace=self.trace,
                             request_scope=lambda url: model_network(url, endpoint), job_id=self.job_id)

    def make_registry(self, settings, deadline, on_event):
        self.check()
        return self.registry_factory(self, settings, deadline, on_event) if self.registry_factory else EmptyFrozenRegistry()

    def make_market(self, settings, deadline, on_event):
        self.check()
        return self.market_factory(self, settings, deadline, on_event) if self.market_factory else EmptyFrozenMarket()

    def fetch_document(self, url, discovered):
        self.check()
        entry = self.documents.get(url)
        if entry is None:
            self.trace('fixture_miss', {'job_id': self.job_id, 'method': 'fetch_document', 'url': url})
            raise ProviderError('fixture_miss', 'URL is outside the frozen document bundle')
        path = (self.root / entry['path']).resolve()
        if not path.is_relative_to(self.root.resolve()):
            raise ProviderError('fixture_miss', 'document path escapes corpus')
        body = path.read_bytes()
        if hashlib.sha256(body).hexdigest() != entry['sha256']:
            raise ProviderError('fixture_corrupt', 'frozen document hash mismatch')
        return {'url': url, 'body': body, 'content_type': 'application/pdf'}
