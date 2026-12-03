"""Persistent camera addresses shared by settings and the settings form."""
import ipaddress
import json
import os
import tempfile
from pathlib import Path

DEFAULTS = {'rvc_ip': '192.168.192.160', 'hik_ip': '192.168.192.253'}


def validate(values):
    result = {}
    for key, label in [('rvc_ip', '3D 相机'), ('hik_ip', '2D 相机')]:
        value = str(values.get(key, '')).strip()
        try:
            address = ipaddress.IPv4Address(value)
            if address.is_unspecified or address.is_multicast or address.is_loopback or int(address) == 0xffffffff:
                raise ValueError()
        except ValueError:
            raise ValueError(f'{label}请输入有效的设备 IPv4 地址') from None
        result[key] = str(address)
    if result['rvc_ip'] == result['hik_ip']:
        raise ValueError('3D 和 2D 相机不能使用相同的 IP 地址')
    return result


def load(data_dir):
    path = Path(data_dir) / 'camera_network.json'
    if not path.exists():
        return {}
    return validate(json.loads(path.read_text(encoding='utf-8')))


def save(data_dir, values):
    values = validate(values)
    directory = Path(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=directory,
                                         prefix='camera_network-', suffix='.tmp', delete=False) as stream:
            name = stream.name
            json.dump(values, stream, indent=2)
        os.replace(name, directory / 'camera_network.json')
    finally:
        if name and Path(name).exists():
            Path(name).unlink()
    return values
