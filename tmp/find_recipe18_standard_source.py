import os,json
from pathlib import Path
os.environ.setdefault('DJANGO_SETTINGS_MODULE','AutomaticOrder.settings')
import django;django.setup()
import numpy as np
from apps.vision.models import RackLocationRecipe
r=RackLocationRecipe.objects.get(pk=18); ref=r.roi_config['cloud_center_reference']; pts=np.asarray(ref['points'],float); probes=pts[np.linspace(0,len(pts)-1,12,dtype=int)]
found=[]
files=list(Path('3d_SDK/pic').glob('*/pointcloud.npy'))+list(Path('media/vision/rack_workbench').rglob('*.npy'))
for path in files:
 try:
  a=np.load(path,mmap_mode='r',allow_pickle=False)
  if a.shape!=tuple(ref['shape']):continue
  b=a.reshape(-1,3)
  if not np.any(np.all(b==probes[0],axis=1)):continue
  n=sum(bool(np.any(np.all(b==p,axis=1))) for p in probes)
  print(str(path),n,flush=True)
  if n==len(probes):found.append(str(path))
 except (OSError,ValueError):pass
Path('tmp/recipe18-standard-source-matches.json').write_text(json.dumps(found),encoding='utf-8')
print('MATCHES',found)
