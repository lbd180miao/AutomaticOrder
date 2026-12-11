"""Serialize S7 byte updates and heartbeat scheduling across local workers."""
import hashlib
import math
import logging
import errno
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from django.conf import settings


_locks_guard = threading.Lock()
_endpoint_locks = {}
_thread_handles = threading.local()


def _get_endpoint_lock(purpose, key):
    lock_key = (purpose, key)
    with _locks_guard:
        lock = _endpoint_locks.get(lock_key)
        if lock is None:
            lock = threading.RLock()
            _endpoint_locks[lock_key] = lock
        return lock


def read_shared_state(handle):
    """Read local coordination metadata, tolerating legacy NUL padding."""
    handle.seek(1)
    return handle.read().strip(b' \t\r\n\x00')


def read_timestamp(saved):
    if not saved:
        return None
    try:
        value = float(saved)
        if math.isfinite(value) and value >= 0:
            return value
    except (ValueError, OverflowError):
        pass
    logging.getLogger(__name__).warning('PLC local timestamp is invalid; resetting scheduling metadata: %r', saved[:80])
    return None


def write_shared_state(handle, value):
    """Replace payload under the endpoint lock; keep byte zero for locking."""
    handle.seek(1)
    handle.write(value)
    handle.truncate(1 + len(value))
    handle.flush()


def _lock_windows(handle, timeout=15):
    """LK_LOCK retries only once a second and can starve behind the sampler."""
    import msvcrt
    deadline = time.perf_counter() + timeout
    while True:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            if time.perf_counter() >= deadline:
                raise TimeoutError('本机 PLC 通信锁等待超时；请检查是否同时运行多个程序副本或调试任务') from exc
            time.sleep(0.02)


@contextmanager
def plc_io(transport, *, purpose='io'):
    # Memory transports are independent PLCs; never block them behind real S7 endpoints.
    if not hasattr(transport, 'address'):
        yield None
        return
    endpoint = (transport.address, transport.tcp_port, transport.rack, transport.slot)
    key = hashlib.sha256(repr(endpoint).encode()).hexdigest()[:24]
    lock_key = (purpose, key)
    active = getattr(_thread_handles, 'active', None)
    if active is None:
        active = {}
        _thread_handles.active = active
    existing = active.get(lock_key)
    if existing is not None:
        # Re-entrant acquisition on the same thread must reuse the held OS lock handle;
        # opening a second fd and calling msvcrt.locking/flock on byte 0 would self-deadlock.
        yield existing
        return
    with _get_endpoint_lock(purpose, key):
        import param_storage
        path = param_storage.runtime_data_dir(getattr(settings, 'DATA_DIR', settings.BASE_DIR)) / 'logs' / f'plc_{purpose}_{key}.lock'
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a+b') as initial:
            if initial.tell() == 0:
                initial.write(b' ')
        with path.open('r+b', buffering=0) as handle:
            if os.name == 'nt':
                import msvcrt
                _lock_windows(handle)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX)
            active[lock_key] = handle
            try:
                yield handle
            finally:
                active.pop(lock_key, None)
                handle.seek(0)
                if os.name == 'nt':
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)


def clear_stale_heartbeat_pause():
    """Clear leftover manual-debug pause markers from disk on server startup."""
    import param_storage
    log_dir = param_storage.runtime_data_dir(getattr(settings, 'DATA_DIR', settings.BASE_DIR)) / 'logs'
    if not log_dir.is_dir():
        return 0
    cleared = 0
    for path in log_dir.glob('plc_io_*.lock'):
        if not path.is_file():
            continue
        key = path.stem[len('plc_io_'):]
        try:
            with _get_endpoint_lock('io', key):
                with path.open('r+b', buffering=0) as handle:
                    if os.name == 'nt':
                        import msvcrt
                        _lock_windows(handle, timeout=2)
                    else:
                        import fcntl
                        fcntl.flock(handle, fcntl.LOCK_EX)
                    try:
                        if read_shared_state(handle) == b'paused':
                            write_shared_state(handle, b'')
                            cleared += 1
                    finally:
                        handle.seek(0)
                        if os.name == 'nt':
                            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            fcntl.flock(handle, fcntl.LOCK_UN)
        except Exception:
            logging.getLogger(__name__).warning('启动清理 PLC 心跳暂停标记失败：%s', path, exc_info=True)
    return cleared


@contextmanager
def plc_read_interval(transport):
    """Share a completion-based read gap across connections and processes."""
    from .plc_db100 import PLC_SCAN_INTERVAL
    with plc_io(transport, purpose='read') as handle:
        previous = read_timestamp(read_shared_state(handle))
        if previous is not None:
            elapsed = time.perf_counter() - previous
            if 0 <= elapsed < PLC_SCAN_INTERVAL:
                time.sleep(PLC_SCAN_INTERVAL - elapsed)
        try:
            yield
        finally:
            # Failed reads also consume a slot; retries cannot form a busy loop.
            write_shared_state(handle, str(time.perf_counter()).encode('ascii'))
