"""Per-computer startup role, shared by the complete deployment executable."""
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit


def _read_role_config(path):
    config = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(config, dict) or config.get('role') not in ('agv', 'external'):
        raise ValueError('deployment.json role must be agv or external')
    return config


def _configure_external_camera(directory):
    gateway_path = directory / 'gateway.json'
    gateway = json.loads(gateway_path.read_text(encoding='utf-8-sig')) if gateway_path.is_file() else {}
    gateway_port = int(gateway.get('port', 8001))
    camera_port = int(os.environ.get('RVC_CAMERA_SERVICE_PORT', '8002'))
    if camera_port == gateway_port:
        camera_port = 8003 if gateway_port == 8002 else 8002
    os.environ['RVC_CAMERA_SERVICE_PORT'] = str(camera_port)
    if url := os.environ.get('RVC_CAMERA_SERVICE_URL'):
        parsed = urlsplit(url)
        if parsed.hostname in ('127.0.0.1', 'localhost', '::1') and parsed.port == gateway_port:
            del os.environ['RVC_CAMERA_SERVICE_URL']


def configure(directory, *, executable=None):
    import param_storage

    directory = Path(directory).resolve()
    local_path = directory / 'deployment.json'
    expected_role = None
    adjacent = None
    if executable is not None:
        executable = Path(executable).resolve()
        expected_role = {'agvcontrol': 'agv', 'externalcontrol': 'external'}.get(executable.stem.lower())
        # Keep the role when a renamed distributed EXE is started with
        # --data-dir. A standalone MyApp.exe has no adjacent role file.
        adjacent = executable.parent / 'deployment.json'
        if expected_role is None and adjacent != local_path and adjacent.is_file():
            expected_role = _read_role_config(adjacent)['role']
    expected_role = getattr(sys, '_automatic_order_build_role', None) or expected_role
    path = local_path if local_path.is_file() else (adjacent if adjacent is not None and adjacent.is_file() else None)
    if path is None:
        if expected_role is not None:
            raise ValueError(f'Missing {local_path}; the {expected_role} deployment cannot start without its role configuration')
        return {}
    config = _read_role_config(path)
    role = config['role']
    os.environ['AUTOMATIC_ORDER_MES_ONLY'] = 'true' if role == 'external' else 'false'
    if expected_role is not None and role != expected_role:
        raise ValueError(f'{path} role must be {expected_role} for this executable')
    if role == 'agv' and (executable is not None or getattr(sys, '_automatic_order_build_role', None) == 'agv'):
        param_storage.validate_agv_params_dir(directory)
    if not (directory / 'agv_gateway.json').is_file():
        raise ValueError('Missing agv_gateway.json; direct MES fallback is disabled')
    # Both roles use the durable gateway protocol. AGV never falls back to MES.
    os.environ['MES_GATEWAY_ENABLED'] = 'true'
    if role == 'external':
        # This machine still supports manual hardware operations. Inherited
        # settings must not make it compete with the AGV at startup.
        for key in ('PLC_LISTENER_AUTO_START', 'RVC_CAMERA_AUTO_START', 'DM_CAMERA_AUTO_CONNECT',
                    'FOAM_STREAM_AUTO_START'):
            os.environ[key] = 'false'
        _configure_external_camera(directory)
        return config
    # AGV listening follows the software lifetime, including old data directories.
    os.environ['PLC_LISTENER_AUTO_START'] = 'true'
    for key, value in {
        'RVC_CAMERA_AUTO_START': config.get('camera_auto_start', True),
        'DM_CAMERA_AUTO_CONNECT': False,
    }.items():
        os.environ.setdefault(key, 'true' if value else 'false')
    return config


_active_gateway = None


def active_gateway():
    return _active_gateway


def start_gateway(directory):
    global _active_gateway
    import threading
    from waitress import create_server
    from mes_gateway_project.gateway import Gateway
    app = Gateway(directory)
    # Bind synchronously: a port conflict must fail startup visibly.
    server = create_server(app, host='0.0.0.0', port=int(app.config.get('port', 8001)), threads=8)
    _active_gateway = app
    threading.Thread(target=app.worker, daemon=True, name='local-mes-worker').start()
    threading.Thread(target=server.run, daemon=True, name='local-mes-http').start()
    return server
