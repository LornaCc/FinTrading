"""An optional business clock; audit timestamps and monotonic deadlines stay real.

Each runner binds its clock explicitly, including child threads. Ordinary app
execution keeps the same wall-clock defaults as before.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timezone
from functools import wraps
from zoneinfo import ZoneInfo

_fixed = ContextVar('business_clock', default=None)


@contextmanager
def business_time(moment):
    if isinstance(moment, str):
        moment = datetime.fromisoformat(moment.replace('Z', '+00:00'))
    if moment is not None and moment.tzinfo is None:
        raise ValueError('business time must include a timezone')
    token = _fixed.set(moment)
    try:
        yield
    finally:
        _fixed.reset(token)


def now(tz=timezone.utc):
    fixed = _fixed.get()
    return fixed.astimezone(tz) if fixed is not None else datetime.now(tz)


def today():
    fixed = _fixed.get()
    return fixed.astimezone(ZoneInfo('Asia/Shanghai')).date() if fixed is not None else date.today()


def runtime_clock(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        runtime = kwargs.get('runtime')
        if runtime is None:
            return function(*args, **kwargs)
        with business_time(runtime.business_time):
            return function(*args, **kwargs)
    return wrapped
