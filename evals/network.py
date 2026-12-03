"""A process audit guard: data sockets and subprocesses fail closed.

Only the adapter's narrow HTTP scope can use network sockets. Install this in
the isolated evaluation worker, not the user's app server.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import sys
import threading

_model_scope = ContextVar('eval_model_network_scope', default=False)
_active = 0
_installed = False
_lock = threading.RLock()
_violations = []


class FrozenNetworkError(RuntimeError):
    pass


def _audit(event, args):
    if not _active:
        return
    blocked = (event in {'subprocess.Popen', 'os.system', 'os.exec', 'os.posix_spawn'}
               or event in {'socket.connect', 'socket.getaddrinfo', 'socket.gethostbyname',
                            'socket.sendto', 'socket.bind'} and not _model_scope.get())
    if blocked:
        with _lock:
            _violations.append({'event': event})
        raise FrozenNetworkError('frozen evaluation blocked ' + event)


@contextmanager
def frozen_network():
    global _active, _installed
    with _lock:
        if not _installed:
            sys.addaudithook(_audit)
            _installed = True
        _active += 1
    try:
        yield
    finally:
        with _lock:
            _active -= 1


@contextmanager
def model_network(url, allowed_endpoint):
    if url != allowed_endpoint:
        raise FrozenNetworkError('model request endpoint differs from configured endpoint')
    token = _model_scope.set(True)
    try:
        yield
    finally:
        _model_scope.reset(token)


def violations():
    with _lock:
        return list(_violations)
