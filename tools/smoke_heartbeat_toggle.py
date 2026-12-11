"""Check packaged AGV PLC heartbeat gating against local S7 and mock external gateway."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from snap7.server import Server
from snap7.type import SrvArea

ROOT = Path(__file__).resolve().parents[1]
release = Path(sys.argv[1]).resolve()
data = ROOT / 'build' / ('heartbeat-smoke-' + uuid.uuid4().hex[:8])
data.mkdir()
shutil.copy2(release / 'db.sqlite3', data / 'db.sqlite3')
shutil.copy2(release / 'deployment.json', data / 'deployment.json')
if (release / 'plc_db_mapping.json').is_file():
    shutil.copy2(release / 'plc_db_mapping.json', data / 'plc_db_mapping.json')


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


gw_port = free_port()
s7_port = free_port()
web_port = free_port()

cfg = json.loads((release / 'agv_gateway.json').read_text(encoding='utf-8-sig'))
token = cfg['token']
cfg['gateway_url'] = f'http://127.0.0.1:{gw_port}'
(data / 'agv_gateway.json').write_text(json.dumps(cfg), encoding='utf-8')
with sqlite3.connect(data / 'db.sqlite3') as db:
    db.execute("UPDATE devices_device SET enabled=0 WHERE device_type!='PLC'")
    db.execute("UPDATE devices_device SET enabled=1, address='127.0.0.1', configuration=? WHERE device_type='PLC'",
               (json.dumps({'rack': 0, 'slot': 1, 'tcp_port': s7_port, 'heartbeat_interval': 10}),))


def start_mock_gateway(port, expected_token):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == '/api/health' and self.headers.get('Authorization') == 'Bearer ' + expected_token:
                body = json.dumps({'success': True, 'role': 'mes_gateway', 'version': 1}).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(401)
            self.end_headers()

        def log_message(self, format, *args):
            return

    httpd = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd


memory = bytearray(256)
memory[70] = 0xAB  # Pre-set bit 0 HIGH to prove offline external clears it to 0 and keeps 0xAA.
server = Server(log=False)
server.register_area(SrvArea.DB, 2, memory)
server.start(tcp_port=s7_port)
env = dict(os.environ)
env.update(PLC_LISTENER_AUTO_START='false', RVC_CAMERA_AUTO_START='false',
           DM_CAMERA_AUTO_CONNECT='false', USE_SIMULATED_DEVICES='false',
           MES_GATEWAY_ENABLED='false', AUTOMATIC_ORDER_REGISTER_STARTUP='false',
           FOAM_STREAM_AUTO_START='false', OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
process = None
gateway = None


def read_health():
    with opener.open(f'http://127.0.0.1:{web_port}/devices/api/health/?view=inspection', timeout=3) as resp:
        return json.load(resp)


try:
    with (data / 'exe.log').open('wb') as log:
        process = subprocess.Popen([str(release / 'AGVControl.exe'), '--data-dir', str(data),
                                    '--port', str(web_port), '--no-browser'], cwd=data, env=env,
                                   stdout=log, stderr=subprocess.STDOUT,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
        # Wait for web server and PLC listener to be online while external gateway is OFFLINE.
        deadline = time.monotonic() + 50
        while time.monotonic() < deadline:
            assert process.poll() is None, f'EXE exited: {process.returncode}; {data}'
            try:
                payload = read_health()
                plc_dev = next((d for d in payload['devices'] if d['kind'] == 'plc'), None)
                ext_dev = next((d for d in payload['devices'] if d['kind'] == 'external'), None)
                if plc_dev and plc_dev['state'] == 'online' and ext_dev and ext_dev['state'] == 'offline':
                    break
            except Exception:
                pass
            time.sleep(0.25)
        else:
            raise TimeoutError(f'Timed out waiting for AGV PLC online with external offline: {data}')

        # Phase 1: External gateway OFFLINE -> bit 0 must be cleared to 0 and stay 0 for 2.5s.
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            assert process.poll() is None, f'EXE exited: {process.returncode}; {data}'
            assert memory[70] & 0xFE == 0xAA, f'Adjacent bits changed: {memory[70]:#x}'
            assert (memory[70] & 1) == 0, f'Heartbeat unexpectedly HIGH while external offline: {memory[70]:#x}'
            time.sleep(0.05)
        payload = read_health()
        assert payload['heartbeat']['status'] == 'external_offline', payload['heartbeat']
        print('PASS phase 1: external offline -> heartbeat cleared to 0, no toggles, UI status=external_offline')

        # Phase 2: External gateway ONLINE -> heartbeat toggles every ~0.5s.
        gateway = start_mock_gateway(gw_port, token)
        changes = []
        previous = bool(memory[70] & 1)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and len(changes) < 7:
            assert process.poll() is None, f'EXE exited: {process.returncode}; {data}'
            assert memory[70] & 0xFE == 0xAA, f'Adjacent bits changed: {memory[70]:#x}'
            value = bool(memory[70] & 1)
            if value != previous:
                changes.append((time.monotonic(), value))
                previous = value
            time.sleep(0.01)
        assert len(changes) == 7, (changes, data)
        gaps = [round(b[0] - a[0], 3) for a, b in zip(changes, changes[1:])]
        assert all(0.4 <= gap <= 0.8 for gap in gaps), gaps
        payload = read_health()
        assert payload['heartbeat']['status'] == 'active', payload['heartbeat']
        print('PASS phase 2: external online -> heartbeat toggles at ~0.5s intervals:', gaps)

        # Phase 3: External gateway stops -> heartbeat drops to 0 and stops toggling.
        gateway.shutdown()
        gateway.server_close()
        gateway = None
        stop_deadline = time.monotonic() + 8
        while time.monotonic() < stop_deadline:
            payload = read_health()
            if payload['heartbeat']['status'] == 'external_offline' and (memory[70] & 1) == 0:
                break
            time.sleep(0.1)
        else:
            raise AssertionError(f'Heartbeat did not stop after external went offline: {payload}')
        hold_deadline = time.monotonic() + 2.5
        while time.monotonic() < hold_deadline:
            assert memory[70] & 0xFE == 0xAA, f'Adjacent bits changed: {memory[70]:#x}'
            assert (memory[70] & 1) == 0, f'Heartbeat resumed while external offline: {memory[70]:#x}'
            time.sleep(0.05)
        print('PASS phase 3: external offline again -> heartbeat stopped & cleared to 0, adjacent bits preserved')
finally:
    if gateway is not None:
        gateway.shutdown()
        gateway.server_close()
    if process is not None and process.poll() is None:
        process.terminate()
        process.wait(timeout=15)
    server.stop()
    server.destroy()
