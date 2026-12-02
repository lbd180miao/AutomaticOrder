import os,json
from pathlib import Path
os.environ.setdefault('DJANGO_SETTINGS_MODULE','AutomaticOrder.settings')
import django; django.setup()
import cv2,numpy as np
from apps.vision.models import RackLocationRecipe
from apps.vision.rack_rivet import build_template
from apps.vision.rack_robot_points import workspace_context,robot_point_difference
r=RackLocationRecipe.objects.get(pk=18)
p=Path('3d_SDK/pic/2026-11-30_POS1_L1_123216')
metadata=json.loads((p/'metadata.json').read_text(encoding='utf-8'))
from apps.vision.rack_cloud_package import load_package
package=load_package(p)
im=cv2.imdecode(np.fromfile(p/'image2d.png',np.uint8),cv2.IMREAD_COLOR)
ref=build_template(package['cloud'],r.roi_config['cloud_center_config'],package['metadata'],im)
ref['measurement']['robot_transform_context']=workspace_context()
robot=robot_point_difference(ref['measurement'],ref,workspace_context())
print(json.dumps({'source':str(p),'points':ref['measurement']['points'],'robot_success':robot['success'],'offsets':robot['offsets']},ensure_ascii=False))
Path('tmp/recipe18-proposed-standard.json').write_text(json.dumps({'source':str(p),'recipe_version':r.updated_at.isoformat(),'reference':ref},ensure_ascii=False,indent=2),encoding='utf-8')
