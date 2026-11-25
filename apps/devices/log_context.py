"""Task identity isolated across requests and explicitly copied to worker threads."""
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from functools import wraps
from uuid import uuid4

_trace = ContextVar('inspection_trace', default='')


def new_trace():
    return uuid4().hex


def current_trace():
    return _trace.get()


def ensure_trace(pending):
    if not pending.get('trace_id'):
        pending['trace_id'] = new_trace()
    return pending['trace_id']


@contextmanager
def trace_scope(trace_id=None):
    value = trace_id or current_trace() or new_trace()
    token = _trace.set(value)
    try:
        yield value
    finally:
        _trace.reset(token)


def traced(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with trace_scope():
            return fn(*args, **kwargs)
    return wrapped


def submit_traced(executor, fn):
    return executor.submit(copy_context().run, fn)
