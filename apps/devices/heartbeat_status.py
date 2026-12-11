"""Thread-safe UI snapshot of the host -> PLC heartbeat output in this process."""
from datetime import datetime
import re
import threading
import time

_lock = threading.Lock()
_sample = {}
_toggle_count = 0


def _extract_short_address(address):
    if not address:
        return ''
    match = re.search(r'(\d+\.\d+)$', str(address).strip())
    return match.group(1) if match else str(address).strip()


def publish(value, address, *, interval=0.5, short_address=None):
    global _sample, _toggle_count
    with _lock:
        _toggle_count += 1
        addr = str(address or '')
        _sample = {
            'value': bool(value),
            'address': addr,
            'short_address': short_address or _extract_short_address(addr),
            'written_at': time.monotonic(),
            'written_at_iso': datetime.now().strftime('%H:%M:%S'),
            'interval': float(interval or 0.5),
            'toggle_count': _toggle_count,
            'state': 'active',
            'detail': '',
            'error': '',
        }


def publish_paused(address=None, *, short_address=None):
    global _sample
    with _lock:
        prev = dict(_sample)
        addr = str(address or prev.get('address') or '')
        _sample = {
            **prev,
            'address': addr,
            'short_address': short_address or _extract_short_address(addr) or prev.get('short_address', ''),
            'state': 'paused',
            'paused_at': time.monotonic(),
            'detail': '',
            'error': '',
        }


def publish_external_offline(address=None, *, short_address=None, detail=''):
    global _sample
    with _lock:
        prev = dict(_sample)
        addr = str(address or prev.get('address') or '')
        _sample = {
            **prev,
            'value': False,
            'address': addr,
            'short_address': short_address or _extract_short_address(addr) or prev.get('short_address', ''),
            'state': 'external_offline',
            'detail': str(detail or ''),
            'error': '',
        }


def clear_paused(address=None, *, short_address=None):
    """Clear manual-debug paused state so UI exits paused immediately on resume."""
    global _sample
    with _lock:
        if _sample.get('state') != 'paused':
            return
        prev = dict(_sample)
        addr = str(address or prev.get('address') or '')
        prev.pop('paused_at', None)
        _sample = {
            **prev,
            'address': addr,
            'short_address': short_address or _extract_short_address(addr) or prev.get('short_address', ''),
            'state': 'resuming',
            'detail': '',
            'error': '',
        }


def publish_error(error, *, address=None, short_address=None):
    global _sample
    with _lock:
        prev = dict(_sample)
        addr = str(address or prev.get('address') or '')
        _sample = {
            **prev,
            'address': addr,
            'short_address': short_address or _extract_short_address(addr) or prev.get('short_address', ''),
            'state': 'error',
            'detail': '',
            'error': str(error or ''),
            'error_at': time.monotonic(),
        }


def reset():
    global _sample, _toggle_count
    with _lock:
        _sample = {}
        _toggle_count = 0


def snapshot(*, listener_running=None, plc_state=None,
             default_address='DB2.DBX70.0', default_short_address='70.0'):
    with _lock:
        sample = dict(_sample)
    written_at = sample.get('written_at')
    age = time.monotonic() - written_at if written_at is not None else None
    interval = float(sample.get('interval') or 0.5)
    stale_after = max(2.0, interval * 4.0)
    state = sample.get('state') or ''
    fresh = (
        state == 'active'
        and age is not None
        and 0 <= age <= stale_after
        and plc_state != 'offline'
    )
    if fresh:
        status = 'active'
    elif state == 'paused':
        status = 'paused'
    elif plc_state == 'offline' or state == 'error':
        status = 'offline'
    elif listener_running is False:
        status = 'stopped'
    elif state == 'external_offline':
        status = 'external_offline'
    else:
        status = 'stale'
    address = sample.get('address') or default_address
    short_address = sample.get('short_address') or _extract_short_address(address) or default_short_address
    return {
        **sample,
        'address': address,
        'short_address': short_address,
        'fresh': fresh,
        'status': status,
        'age': round(age, 1) if age is not None else None,
        'interval': interval,
    }
