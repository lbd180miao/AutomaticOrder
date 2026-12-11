"""Smoke-test with an owner-signed local license, then restore and audit delivery license.

No bypass flag or test key is included in the application. The temporary license
is removed even when page verification fails. Final delivery stays AGV-bound.
"""
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from machine_license import disk_fingerprint, read_disk_serials, verify_document
from issue_machine_license import issue


def main():
    release = Path(sys.argv[1]).resolve()
    license_path = release / 'AGVControl/machine-license.json'
    original = license_path.read_bytes()
    expected = verify_document(json.loads(original))
    serial = read_disk_serials()[0]
    try:
        issue(serial, license_path)
        subprocess.run([sys.executable, str(ROOT / 'tools/smoke_release_pages.py'), *sys.argv[1:]], check=True)
    finally:
        license_path.write_bytes(original)
    assert license_path.read_bytes() == (ROOT / 'licenses/agv-machine-license.json').read_bytes()
    env = dict(os.environ, AUTOMATIC_ORDER_REGISTER_STARTUP='false')
    # Use the direct worker dispatcher to avoid creating guardian log files.
    agv = release / 'AGVControl/AGVControl.exe'
    result = subprocess.run([str(agv), '--hik-capture', '--license-rejection-probe'],
                            capture_output=True, timeout=40, env=env)
    local_match = any(disk_fingerprint(s) == expected['disk_sha256'] for s in read_disk_serials())
    if local_match:
        raise RuntimeError('Final wrong-machine test requires a build host different from target AGV')
    assert result.returncode != 0 and b'AGV_LICENSE_MACHINE_MISMATCH' in result.stderr, result.stderr
    # A renamed AGV binary must still enforce its embedded AGV role.
    import shutil
    renamed = agv.with_name('ExternalControl.exe')
    assert not renamed.exists()
    try:
        shutil.copy2(agv, renamed)
        result = subprocess.run([str(renamed), '--hik-capture', '--license-rejection-probe'],
                                capture_output=True, timeout=40, env=env)
        assert result.returncode != 0 and b'AGV_LICENSE_MACHINE_MISMATCH' in result.stderr, result.stderr
    finally:
        renamed.unlink(missing_ok=True)
    try:
        license_path.unlink()
        result = subprocess.run([str(agv), '--hik-capture'], capture_output=True, timeout=40, env=env)
        assert result.returncode != 0 and b'LicenseError' in result.stderr
        tampered = json.loads(original)
        tampered['payload']['disk_sha256'] = disk_fingerprint(serial)
        license_path.write_text(json.dumps(tampered), encoding='utf-8')
        result = subprocess.run([str(agv), '--hik-capture'], capture_output=True, timeout=40, env=env)
        assert result.returncode != 0 and b'LicenseError' in result.stderr and b'InvalidSignature' in result.stderr
    finally:
        license_path.write_bytes(original)
    if '--agv-only' not in sys.argv:
        assert not (release / 'ExternalControl/machine-license.json').exists()
    (release / 'machine-license-audit.json').write_text(json.dumps({
        'delivery_license_restored': True, 'signature_valid': True,
        'wrong_machine_rejected_before_camera_dispatch': True,
        'renamed_agv_still_rejected': True, 'missing_license_rejected': True,
        'tampered_license_rejected': True,
        'agv_pages_tested_with_temporary_signed_build_host_license': True,
        'target_disk_sha256': expected['disk_sha256'],
    }, indent=2), encoding='utf-8')
    print('PASS: final AGV license restored; build computer rejected.')


if __name__ == '__main__':
    main()
