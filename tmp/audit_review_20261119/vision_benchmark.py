"""Offline measurements of existing capture persistence and rivet ROI scan."""
import os,sys,json,time
from pathlib import Path
from unittest.mock import Mock
from types import SimpleNamespace
ROOT=Path(__file__).resolve().parents[2]
OUT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT))
os.environ['DJANGO_SETTINGS_MODULE']='AutomaticOrder.settings'
os.environ['AUTOMATIC_ORDER_DATA_DIR']=str(OUT)
import django
django.setup()
from django.test import override_settings
import numpy as np
import cv2
cv2.setNumThreads(2)
from apps.vision.rack_location import Rack3DLocator
from apps.vision.algorithms.rivet_vendor.localize_rivets import detect_image
from apps.workflow.station_service import StationWorkflowService

results={}
def emit(key,value):
    results[key]=value
    print(key,json.dumps(value,ensure_ascii=False),flush=True)
    (OUT/'vision_benchmark.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')

# Run the real failure handler with only PLC I/O replaced.
service=object.__new__(StationWorkflowService)
service._write=Mock()
service._write_failure_result(SimpleNamespace(io_state={'pending':{'trigger':'position_trigger'}},phase=''))
emit('position_failure_writes',[list(call.args[:2]) for call in service._write.call_args_list])

import sqlite3
from apps.vision.rack_cloud_service import evaluate_cloud
with sqlite3.connect((ROOT/'db.sqlite3').as_uri()+'?mode=ro',uri=True) as db:
    row=db.execute('SELECT r.id,r.roi_config FROM vision_plcvisiondefaults d JOIN vision_racklocationrecipe r ON r.id=d.rack_recipe_id WHERE d.id=1').fetchone()
    if row:
        cfg=json.loads(row[1] or '{}')
        try:
            evaluate_cloud(SimpleNamespace(roi_config=cfg),np.ones((12,12,3)),{'source':'rvc_camera'},save_record=False)
        except Exception as exc:
            emit('current_default_recipe',dict(id=row[0],algorithm=cfg.get('cloud_center_config',{}).get('algorithm'),
                exception=type(exc).__name__,message=str(exc)))

source=ROOT/'media/vision/rack_workbench/2026/11/15/rack_workbench_053757_369985.npy'
image_path=source.with_name(source.stem+'_image2d.png')
if source.is_file() and image_path.is_file():
    cloud=np.load(source,allow_pickle=False)
    image=cv2.imdecode(np.fromfile(image_path,np.uint8),cv2.IMREAD_UNCHANGED)
    gray=image if image.ndim==2 else cv2.cvtColor(image,cv2.COLOR_BGR2GRAY)
    locator=Rack3DLocator()
    timings=[]
    with override_settings(MEDIA_ROOT=OUT/'benchmark_media'):
        for i in range(3):
            start=time.perf_counter()
            locator._persist_workbench_frame(cloud,image,{'source':'audit_offline'})
            timings.append(round((time.perf_counter()-start)*1000,2))
    emit('persist_existing_cloud',dict(shape=list(cloud.shape),source=source.relative_to(ROOT).as_posix(),times_ms=timings,
        output_bytes=sum(p.stat().st_size for p in (OUT/'benchmark_media').rglob('*') if p.is_file())))
    for size in (100,300,600):
        if size>min(gray.shape):
            continue
        roi=(max(0,gray.shape[1]//2-size//2),max(0,gray.shape[0]//2-size//2),size,size)
        start=time.perf_counter()
        hits,counts=detect_image(gray,roi)
        emit('rivet_roi_'+str(size),dict(roi=list(roi),elapsed_ms=round((time.perf_counter()-start)*1000,2),candidates=len(hits),counts=counts))
else:
    emit('capture_fixture',dict(available=False))
