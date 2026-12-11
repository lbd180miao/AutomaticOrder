"""Owner-only issuer; the private key is outside the repository and releases."""
import argparse
import base64
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

DEFAULT_KEY = Path.home() / '.codex/private/AutomaticOrder/license-ed25519.pem'


def initialize_key(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        key = Ed25519PrivateKey.generate()
        with path.open('xb') as stream:
            stream.write(key.private_bytes(serialization.Encoding.PEM,
                         serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
    public_path = ROOT / 'license_public_key.py'
    content = '# Public verification key only. Never put the signing key in this project.\nPUBLIC_KEY_HEX = ' + repr(public) + '\n'
    if public_path.exists() and public_path.read_text() != content:
        raise RuntimeError('Existing public key differs; refuse to rotate it implicitly')
    public_path.write_text(content, encoding='ascii')


def issue(serial, output, key_path=DEFAULT_KEY):
    from machine_license import canonical, disk_fingerprint, verify_document
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    payload = dict(version=1, product='AutomaticOrder', role='agv', expires=None,
                   disk_sha256=disk_fingerprint(serial), issued_at=datetime.now(timezone.utc).isoformat())
    document = dict(payload=payload, signature=base64.b64encode(key.sign(canonical(payload))).decode('ascii'))
    verify_document(document)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding='utf-8')
    return document


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--initialize', action='store_true')
    parser.add_argument('--key', type=Path, default=DEFAULT_KEY)
    parser.add_argument('--serial')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.initialize:
        initialize_key(args.key)
    if args.serial and args.output:
        issue(args.serial, args.output, args.key)
        print('Signed license written:', args.output)
    elif not args.initialize:
        parser.error('--serial and --output are required')
