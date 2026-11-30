"""Freeze the migrated build database for preservation checks before cleanup."""
import sqlite3
from contextlib import closing
from pathlib import Path
stage = Path(__file__).resolve().parents[1] / 'build/distributed_seed'
source = stage / 'db.sqlite3'
if not source.is_file():
    raise FileNotFoundError(source)
with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)) as src, closing(sqlite3.connect(stage / 'preserved-baseline.sqlite3')) as dest:
    src.backup(dest)
print('Frozen recipe and calibration preservation baseline.')
