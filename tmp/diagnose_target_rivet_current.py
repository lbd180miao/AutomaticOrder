import json,sys
from pathlib import Path
sys.path.insert(0,str(Path.cwd()))
import numpy as np,cv2
from apps.vision.rack_rivet_detection import detect_image
from apps.vision.algorithms.rivet_vendor.localize_rivets import measure_with_fallback
p=Path('C:/Users/11410/Desktop/pic1/pic1/2026-12-02_14-12-14_636000_18')
im=cv2.imread(str(p/'image2d.png'),0); cloud=np.load(p/'pointcloud.npy').reshape(*im.shape,3)
cfg=json.loads((p/'roi_config.json').read_text(encoding='utf-8')); print(cfg.keys())
for roi in [dict(target='P1',x=285,y=615,width=75,height=75),dict(target='P2',x=720,y=605,width=75,height=75),dict(target='P3',x=1165,y=595,width=75,height=75)]:
 x,y,w,h=[int(roi[k]) for k in ('x','y','width','height')]; hits,counts=detect_image(im,(x,y,w,h)); print(roi,hits,counts)
 for hit in hits[:1]: print(measure_with_fallback(cloud,hit))
 cv2.imwrite('tmp/'+roi['target']+'.png',cv2.resize(im[y:y+h,x:x+w],None,fx=4,fy=4))


