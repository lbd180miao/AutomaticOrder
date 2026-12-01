"""Publish and expire the two filesystem history archives under a shared lock."""
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import threading
import time
from contextlib import contextmanager
from contextlib import closing

from django.conf import settings

INTERVAL = 2 * 24 * 60 * 60
logger = logging.getLogger(__name__)
_timer_lock = threading.Lock()
_timer_thread = None
_timer_stop = threading.Event()


@contextmanager
def locked_state():
    path = Path(settings.DATA_DIR) / '.vision-history-cycle.sqlite3'
    with closing(sqlite3.connect(path, timeout=120)) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA busy_timeout=120000')
        with db:
            db.execute('BEGIN IMMEDIATE')
            yield db


def publish(staging, destination):
    with locked_state():
        os.replace(staging, destination)


def clean_if_due(now=None):
    now = time.time() if now is None else now
    with locked_state() as db:
        db.execute('CREATE TABLE IF NOT EXISTS cycle (id INTEGER PRIMARY KEY, started REAL NOT NULL)')
        row = db.execute('SELECT started FROM cycle WHERE id=1').fetchone()
        if row and now < row[0] + INTERVAL:
            return row[0] + INTERVAL - now
        if row:
            for sdk, path in (('2d_SDK', settings.FOAM_HISTORY_PACKAGE_DIR),
                              ('3d_SDK', settings.VISION_HISTORY_PACKAGE_DIR)):
                root = Path(path)
                if root.resolve() != Path(settings.DATA_DIR).resolve() / sdk / 'pic1':
                    raise ValueError(f'无效历史目录：{root}')
                if not root.exists():
                    continue
                for entry in root.iterdir():
                    try:
                        if entry.is_symlink():
                            entry.unlink()
                        elif entry.is_dir() and (getattr(entry.lstat(), 'st_file_attributes', 0)
                                                 & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                            entry.rmdir()
                        elif entry.is_dir():
                            shutil.rmtree(entry)
                        else:
                            entry.unlink()
                    except OSError:
                        pass
            from .recipe_paths import HISTORY_PACKAGE_NAME_RE, configured_custom_history_3d_dirs
            for custom_root in configured_custom_history_3d_dirs():
                try:
                    if not custom_root.is_dir():
                        continue
                    for entry in custom_root.iterdir():
                        if entry.is_symlink() or not entry.is_dir():
                            continue
                        if getattr(entry.lstat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                            continue
                        if HISTORY_PACKAGE_NAME_RE.fullmatch(entry.name) and (entry / 'metadata.json').is_file():
                            shutil.rmtree(entry)
                except OSError:
                    logger.warning('自定义 3D 历史记录目录清理失败：%s', custom_root, exc_info=True)
        db.execute('INSERT OR REPLACE INTO cycle VALUES (1, ?)', (now,))
    return INTERVAL


def start_history_timer():
    global _timer_thread, _timer_stop
    with _timer_lock:
        if _timer_thread is not None and _timer_thread.is_alive():
            return
        _timer_stop = threading.Event()
        stop = _timer_stop
        _timer_thread = threading.Thread(target=_history_loop, args=(stop,),
                                         name='vision-history-cleanup', daemon=True)
        _timer_thread.start()


def _history_loop(stop):
    from django.db import close_old_connections
    while not stop.is_set():
        try:
            close_old_connections()
            delay = clean_if_due()
        except Exception:
            logger.exception('视觉历史文件清理失败，稍后重试')
            delay = 60
        finally:
            close_old_connections()
        stop.wait(max(1, min(3600, delay)))


def stop_history_timer():
    with _timer_lock:
        _timer_stop.set()
        thread = _timer_thread
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=5)
