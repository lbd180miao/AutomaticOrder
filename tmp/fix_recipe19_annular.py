import os,json,copy,time
from pathlib import Path
os.environ.setdefault('DJANGO_SETTINGS_MODULE','AutomaticOrder.settings')
import django
django.setup()
import cv2,numpy as np
from django.core import signing
from django.test import RequestFactory
from apps.vision.models import RackLocationRecipe
from apps.vision.rack_dual_point_views import save_config,SALT
from apps.vision.rack_rivet import measure
root=Path.cwd()
folder=root/'3d_SDK/pic1/2026-12-01_18-06-58_891255_1'
path=folder/'image2d.png'
image=cv2.imdecode(np.fromfile(path,np.uint8),cv2.IMREAD_COLOR)
config={'algorithm':'rivet','rack_layers':4,'imageSize':[1440,1080],'rois':[dict(id=f'roi{i+1}',target=f'P{i+1}_rivet',x=b[0],y=b[1],width=b[2],height=b[3]) for i,b in enumerate([(286,228,115,100),(760,230,165,100),(1255,245,139,85)])]}
cloud=np.load(folder/'pointcloud.npy')
metadata=json.loads((folder/'metadata.json').read_text(encoding='utf-8'))
start=time.perf_counter()
result=measure(cloud,image,config,metadata)
elapsed=(time.perf_counter()-start)*1000
assert result['success'],result['errorMessage']
recipe=RackLocationRecipe.objects.get(pk=19)
old=copy.deepcopy(recipe.roi_config)
backup=root/'backups/recipe19-before-annular-20261201.json'
if backup.exists(): raise RuntimeError('Backup already exists; do not overwrite')
backup.write_text(json.dumps({'id':recipe.pk,'layer_count':recipe.layer_count,'roi_config':old},ensure_ascii=False,indent=2),encoding='utf-8')
stat=path.stat()
token=signing.dumps({'path':str(path),'mtime':stat.st_mtime_ns,'size':stat.st_size},salt=SALT)
request=RequestFactory().post('/vision/api/rack-location/dual-point/save/',data=json.dumps({'recipe_id':19,'image_token':token,'config':config}),content_type='application/json')
response=save_config(request)
assert response.status_code==200,response.content
recipe.refresh_from_db()
assert recipe.roi_config['cloud_center_reference']==old['cloud_center_reference']
assert recipe.roi_config['cloud_center_config']==config
assert recipe.layer_count==4
report={'source_frame':str(folder),'recipe_id':19,'config':config,'elapsed_ms':round(elapsed,1),'result':result,'old_template_preserved':True,'plc_written':False,'requires_new_standard':True}
(root/'tmp/recipe19-annular-verification.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
for i,p in enumerate(result['points']):
 u,v=map(round,p['pixel']);cv2.circle(image,(u,v),20,(0,255,0),2);cv2.drawMarker(image,(u,v),(0,255,0),cv2.MARKER_CROSS,12,1);cv2.putText(image,f'P{i+1}: {p["status"]}',(u-75,v-30),cv2.FONT_HERSHEY_SIMPLEX,.55,(0,255,0),1)
cv2.imwrite(str(root/'tmp/recipe19-annular-verified.png'),image[210:345])
print(json.dumps({'elapsed_ms':report['elapsed_ms'],'points':result['points'],'backup':str(backup),'saved':json.loads(response.content)},ensure_ascii=False))
