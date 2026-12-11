"""Explicit HALCON runtime allowlist and per-user deployment setup."""
import os
import shutil
from pathlib import Path

RUNTIME_NAME = 'HALCON-19.11-Progress'
RUNTIME_FILES = ('bin/x64-win64/halcon.dll', 'bin/dotnet35/halcondotnet.dll')


def runtime_source():
    import pefile
    root = Path(os.environ.get('HALCON_PACKAGE_ROOT') or os.environ.get('HALCONROOT')
                or 'D:/software/HALCON-19.11-Progress')
    for relative in RUNTIME_FILES:
        if not (root / relative).is_file():
            raise FileNotFoundError(f'Missing HALCON 19.11 runtime: {root / relative}')
        with pefile.PE(str(root / relative)) as binary:
            version = binary.VS_FIXEDFILEINFO[0].FileVersionMS
            if (version >> 16, version & 0xffff) != (19, 11):
                raise ValueError(f'Expected HALCON 19.11: {root / relative}')
            if relative == RUNTIME_FILES[0] and binary.FILE_HEADER.Machine != 0x8664:
                raise ValueError(f'Expected x64 HALCON: {root / relative}')
    return root


def package_runtime(folder, executable):
    source = runtime_source()
    for relative in RUNTIME_FILES:
        target = folder / RUNTIME_NAME / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / relative, target)
    shutil.copy2(Path(__file__).with_name('setup_halcon.ps1'), folder / 'setup_halcon.ps1')
    (folder / '使用包内HALCON启动.cmd').write_text(
        '@echo off\nsetlocal\n'
        'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup_halcon.ps1"\n'
        'if errorlevel 1 (\n  pause\n  exit /b 1\n)\n'
        f'set "HALCONROOT=%~dp0{RUNTIME_NAME}"\n'
        'set "HALCONARCH=x64-win64"\n'
        'set "PATH=%HALCONROOT%\\bin\\x64-win64;%PATH%"\n'
        f'"%~dp0{executable}" %*\nexit /b %errorlevel%\n', encoding='ascii')
