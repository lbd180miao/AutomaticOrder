"""Read-only application audit; mocked hardware/network, isolated output databases."""
import os
import sys
import json
import time
import threading
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
os.environ['DJANGO_SETTINGS_MODULE'] = 'AutomaticOrder.settings'
os.environ['AUTOMATIC_ORDER_DATA_DIR'] = str(OUT)
for key in ('PLC_LISTENER_AUTO_START', 'RVC_CAMERA_AUTO_START', 'FOAM_STREAM_AUTO_START'):
    os.environ[key] = 'false'
import django
django.setup()
import numpy as np
import cv2

results = {}
def publish(name, value):
    results[name] = value
    print(name, json.dumps(value, ensure_ascii=False), flush=True)
    (OUT/'simulation.json').write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')

# Inspect the real installed transport; intercept HTTP and WSDL only.
from apps.mes.yfpo_soap_client import _make_zeep_client
with patch('zeep.Client', side_effect=lambda *a, **kw: kw['transport']):
    transport = _make_zeep_client('http://audit.invalid/?wsdl', timeout=.05)
    observed = {}
    def slow_post(*a, **kw):
        observed['http_timeout'] = kw['timeout']
        time.sleep(.2)
        return Mock(content=b'', encoding='utf-8')
    with patch.object(transport.session, 'post', side_effect=slow_post):
        started = time.perf_counter()
        transport.post('http://audit.invalid/', b'', {})
    publish('soap_timeout', dict(configured_seconds=.05, elapsed_seconds=round(time.perf_counter()-started,3), **observed))

# Exercise real 3D capture/calculate queue orchestration without a database or camera.
from apps.workflow.station_service import ExistingVisionGateway
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
gateway = ExistingVisionGateway(service=object())
captures, calculations = [], []
started = time.perf_counter()
def acquire(**kw):
    captures.append(time.perf_counter()-started)
    return {'audit': len(captures)}
def calculate(*a, **kw):
    time.sleep(.15)
    calculations.append(time.perf_counter()-started)
    return dict(is_success=True, **{'compensation_'+a:0 for a in ('x','y','z','x2','y2','z2')})
with patch('apps.vision.models.VisionTask.objects.create', return_value=Mock(pk=1)), patch(
    'apps.vision.plc_defaults.get_default_recipe', return_value=SimpleNamespace(pk=1,layer_no=1)), patch(
    'apps.vision.rack_location.Rack3DLocator.acquire_workbench', side_effect=acquire), patch(
    'apps.vision.rack_location.Rack3DLocator.persist_workbench', side_effect=lambda x:x), patch(
    'apps.devices.plc_position_debug.capture_position', side_effect=calculate), patch('apps.workflow.station_service.record'):
    futures=[]
    for i in range(20):
        futures.append(gateway.submit_position())
        time.sleep(.02)
    unfinished = sum(not f.done() for f in futures)
    for f in futures:
        f.result(10)
    for executor in gateway._capture_executors.values():
        executor.shutdown()
    gateway._position_executor.shutdown()
publish('position_queue', dict(jobs=20, trigger_interval_s=.02, injected_calculation_s=.15,
    pending_after_submission=unfinished, final_latency_s=round(calculations[-1]-captures[-1],3),
    total_seconds=round(calculations[-1],3)))

# A permanently unwritable NG log: capture continues but inference stops advancing.
from apps.vision.foam_live import LiveFoamRuntime
from apps.devices.adapters.camera import CameraAdapter
runtime = LiveFoamRuntime()
detector = Mock()
detector.process.return_value = dict(state='FALLEN', sides={}, elapsed_ms=1, timestamp=0, frame_id=0)
def capture(*a, **kw):
    time.sleep(.01)
    return np.zeros((48,64),np.uint8)
with patch('apps.vision.foam_live.FoamStreamInspector', return_value=detector), patch.object(
    CameraAdapter,'acquire_frame',side_effect=capture) as captured, patch.object(
    CameraAdapter,'decode_frame',side_effect=lambda x:x), patch.object(CameraAdapter,'close_worker'), patch.object(
    CameraAdapter,'_stream_active',False), patch('apps.vision.foam_ng_log.record',side_effect=OSError('audit disk full')) as saved:
    runtime.start()
    time.sleep(2.3)
    state=runtime.status()
    runtime.stop()
    publish('ng_disk_failure', dict(duration_seconds=2.3,captured_frames=captured.call_count,
        inferred_frames=detector.process.call_count,save_attempts=saved.call_count,
        running=state['running'],stale=state['stale'],error=state['processing_error']))

# Actual algorithm and JPEG cost using existing templates; no accuracy claim.
from apps.vision.algorithms.foam_stream import FoamStreamInspector
from apps.vision.foam_video_sessions import encode_preview
profile=ROOT/'media/vision/foam_stream_templates/pic2/profile.json'
cv2.setNumThreads(2)
started=time.perf_counter()
inspector=FoamStreamInspector(profile)
initialization=time.perf_counter()-started
frames=[cv2.imread(str(profile.parent/name)) for name in ('far.png','near.png')]
times=[]
preview_times=[]
states={}
for i in range(100):
    frame=frames[(i//50)%2]
    started=time.perf_counter()
    result=inspector.process(frame,timestamp=i*.1,frame_id=i)
    times.append((time.perf_counter()-started)*1000)
    started=time.perf_counter()
    encode_preview(frame,result)
    preview_times.append((time.perf_counter()-started)*1000)
    states[result['state']]=states.get(result['state'],0)+1
publish('foam_algorithm',dict(frames=100,opencv_threads=2,initialization_ms=round(initialization*1000,2),
    mean_ms=round(float(np.mean(times)),2),p95_ms=round(float(np.percentile(times,95)),2),max_ms=round(max(times),2),
    preview_mean_ms=round(float(np.mean(preview_times)),2),states=states))

# Measure persistent NG write cost and actual database growth in isolated directory.
from apps.vision.foam_ng_log import record
times=[]
for i in range(100):
    started=time.perf_counter()
    record('audit-'+str(i),result)
    times.append((time.perf_counter()-started)*1000)
publish('ng_storage',dict(records=100,mean_ms=round(float(np.mean(times)),2),p95_ms=round(float(np.percentile(times,95)),2),
    database_bytes=(OUT/'foam_ng.sqlite3').stat().st_size))
