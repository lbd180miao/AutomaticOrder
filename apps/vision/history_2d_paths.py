"""Calendar and verdict folders for individual 2D inspections."""
from pathlib import Path
from django.utils import timezone


def create_record_directory(root, timestamp, passed):
    local = timezone.localtime(timestamp)
    parent = (Path(root) / local.strftime('%Y') / local.strftime('%Y%m')
              / local.strftime('%Y%m%d') / ('OK' if passed else 'NG'))
    parent.mkdir(parents=True, exist_ok=True)
    name = local.strftime('%H%M%S')
    index = 0
    while True:
        folder = parent / (name if index == 0 else f'{name}_{index}')
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            index += 1
