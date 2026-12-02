from pathlib import Path
import json,cv2,sys,collections
sys.path.insert(0,str(Path.cwd()))
from apps.vision.algorithms.foam_stream import FoamStreamInspector,FourLayerWindowDecision,annotate
cv2.setNumThreads(2);root=Path('2d_SDK/pic2/四层料架');vs=sorted(root.glob('*.avi'));allrows=[]
for n in [0,1,2,4,5,6,8,11,13,16,18]:
 p=vs[n];d=FoamStreamInspector('media/vision/foam_stream_templates/rack4/profile.json',foam_algorithm='rack_4');c=cv2.VideoCapture(str(p));meta=json.loads(p.with_suffix('.json').read_text('utf-8')) if p.with_suffix('.json').exists() else {};rs=[]
 for i in range(6):
  ok,f=c.read()
  if not ok:break
  r=d.process(f,timestamp=meta.get('timestamps',[j/c.get(5) for j in range(30)])[i],frame_id=i);rs.append(r)
  if n==5 and i==3:cv2.imencode('.jpg',annotate(cv2.resize(f,(1200,800)),r))[1].tofile('tmp/foam_four_v2/clip06_corrected.jpg')
 c.release();print(n+1,collections.Counter(r['state'] for r in rs),[(i,{s:(x['observation'],x.get('defect_type'),x.get('slot_height_ratio')) for s,x in r['sides'].items()}) for i,r in enumerate(rs) if r['registration']['status']=='REGISTERED'],flush=True);allrows.append({'clip':n+1,'frames':rs})
Path('tmp/foam_four_v2/probe.json').write_text(json.dumps(allrows,ensure_ascii=False,indent=2),'utf-8')
