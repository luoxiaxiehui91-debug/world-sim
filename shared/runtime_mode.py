"""Per-call sandbox boundary, including nested narration and token accounting."""
from contextlib import contextmanager
from contextvars import ContextVar

_sandbox = ContextVar('worldsim_sandbox', default=False)


def is_sandbox():
    return _sandbox.get()


@contextmanager
def sandbox():
    token = _sandbox.set(True)
    try:
        yield
    finally:
        _sandbox.reset(token)
