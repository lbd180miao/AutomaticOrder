"""Offline AGV licensing. Only the public verification key ships to customers."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from license_public_key import PUBLIC_KEY_HEX


class LicenseError(RuntimeError):
    pass


def canonical(payload):
    return json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')


def normalize_serial(value):
    # WMI/storage drivers can insert spaces and separators in NVMe serials.
    return ''.join(c for c in str(value).upper() if c.isascii() and c.isalnum())


def disk_fingerprint(serial):
    normalized = normalize_serial(serial)
    if len(normalized) < 8 or normalized in {'DEFAULTSTRING', 'TOBEFILLEDBYOEM', '00000000'}:
        raise LicenseError('硬盘序列号无效，无法进行机器授权。')
    return hashlib.sha256(('AutomaticOrder:disk:v1:' + normalized).encode('ascii')).hexdigest()


def read_disk_serials():
    if os.name != 'nt':
        raise LicenseError('AGV 机器授权仅支持 Windows。')
    powershell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    try:
        result = subprocess.run(
            [str(powershell), '-NoProfile', '-NonInteractive', '-Command',
             '[Console]::OutputEncoding=[Text.Encoding]::UTF8; '
             '@(Get-CimInstance Win32_DiskDrive -ErrorAction Stop | '
             'ForEach-Object { $_.SerialNumber }) | ConvertTo-Json -Compress'],
            capture_output=True, timeout=25, check=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        values = json.loads(result.stdout.decode('utf-8-sig'))
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, list) or not any(isinstance(v, str) and v.strip() for v in values):
            raise ValueError('No disk serial')
        return [v for v in values if isinstance(v, str) and v.strip()]
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise LicenseError('无法读取硬盘序列号，AGV 已停止启动。请检查 Windows WMI 服务后重试。') from exc


def verify_document(document):
    try:
        payload = document['payload']
        signature = base64.b64decode(document['signature'], validate=True)
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(PUBLIC_KEY_HEX)).verify(signature, canonical(payload))
        if (payload['version'] != 1 or payload['product'] != 'AutomaticOrder' or
                payload['role'] != 'agv' or payload['expires'] is not None or
                len(payload['disk_sha256']) != 64):
            raise ValueError('Unsupported license')
        return payload
    except Exception as exc:
        raise LicenseError('AGV 授权文件无效或已被修改，请联系软件提供方重新授权。') from exc


def check_agv_license(directory):
    try:
        document = json.loads((Path(directory) / 'machine-license.json').read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as exc:
        raise LicenseError('缺少或无法读取 machine-license.json，AGV 已停止启动。') from exc
    payload = verify_document(document)
    fingerprints = set()
    for serial in read_disk_serials():
        try:
            fingerprints.add(disk_fingerprint(serial))
        except LicenseError:
            pass
    if payload['disk_sha256'] not in fingerprints:
        raise LicenseError('AGV_LICENSE_MACHINE_MISMATCH: 此 AGV 软件未授权在当前电脑运行（硬盘不匹配）。更换硬盘后请重新授权。')
    return payload


def enforce_startup():
    # This value is compiled into separate entry scripts, never read from config,
    # environment, the filename, or the writable persistent data directory.
    role = getattr(sys, '_automatic_order_build_role', None)
    if role == 'agv':
        check_agv_license(Path(sys.executable).resolve().parent)
    return role
