"""Date/severity log storage. Keep today and the preceding four days."""
import logging
from datetime import datetime, timedelta
from pathlib import Path
import re
import threading


def cleanup(root, today=None):
    root = Path(root).resolve()
    cutoff = (today or datetime.now().date()) - timedelta(days=4)
    if not root.exists():
        return
    for file in root.glob('*.log'):
        if file.is_symlink() or not file.is_file():
            continue
        try:
            if datetime.fromtimestamp(file.stat().st_mtime).date() < cutoff:
                file.unlink()
        except OSError:
            pass
    for directory in root.iterdir():
        if directory.is_symlink() or not directory.is_dir():
            continue
        try:
            day = datetime.strptime(directory.name, '%Y-%m-%d').date()
        except ValueError:
            continue
        if day >= cutoff:
            continue
        # Only owned log files; never remove locks, images or arbitrary trees.
        for level in ('Error', '警告', 'INFO'):
            folder = directory / level
            if folder.is_symlink() or not folder.is_dir():
                continue
            for file in folder.glob('*.log'):
                if file.is_symlink() or file.resolve().parent != folder.resolve():
                    continue
                try:
                    file.unlink()
                except OSError:
                    pass  # Another process can still hold a native crash log.
            try:
                folder.rmdir()
            except OSError:
                pass
        try:
            directory.rmdir()
        except OSError:
            pass


def log_path(root, filename, level=logging.INFO, day=None):
    day = day or datetime.now().date()
    directory = Path(root) / day.isoformat()
    for name in ('Error', '警告', 'INFO'):
        (directory / name).mkdir(parents=True, exist_ok=True)
    severity = 'Error' if level >= logging.ERROR else '警告' if level >= logging.WARNING else 'INFO'
    return directory / severity / filename


class DailyLevelHandler(logging.Handler):
    def __init__(self, root, filename='application.log'):
        super().__init__(logging.INFO)
        self.root = Path(root)
        self.filename = filename
        self._day = None

    def emit(self, record):
        try:
            day = datetime.now().date()
            if self._day != day:
                cleanup(self.root, day)
                self._day = day
            with log_path(self.root, self.filename, record.levelno, day).open('a', encoding='utf-8') as stream:
                stream.write(self.format(record) + '\n')
        except Exception:
            self.handleError(record)


class LogOutput:
    """Route complete console lines, keeping traceback continuations together."""
    def __init__(self, root, filename):
        self.handler = DailyLevelHandler(root, filename)
        self.level = logging.INFO

    def write(self, text):
        for line in text.splitlines():
            match = re.search(r'(?:^|\]\s*|\s)(DEBUG|INFO|WARNING|ERROR|CRITICAL)\b', line)
            if match:
                self.level = getattr(logging, match.group(1))
            elif line.startswith('Traceback (most recent call last):'):
                self.level = logging.ERROR
            self.handler.handle(logging.LogRecord('console', self.level, '', 0, line, (), None))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.handler.close()


def capture_output(process, root, filename):
    def drain():
        with LogOutput(root, filename) as output:
            try:
                for line in process.stdout:
                    output.write(line.decode('utf-8', errors='replace') if isinstance(line, bytes) else line)
            finally:
                process.stdout.close()
    threading.Thread(target=drain, daemon=True, name='log-' + filename).start()
