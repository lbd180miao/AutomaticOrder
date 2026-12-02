from pathlib import Path
import sys,json,cv2,collections
sys.path.insert(0,str(Path.cwd()))
from apps.vision.algorithms.foam_stream import FoamStreamInspector
cv2.setNumThreads(2)
rows=[]
for p in sorted(Path('2d_SDK/pic2/四层料架').glob('*.avi')):
 d=FoamStreamInspector('media/vision/foam_stream_templates/rack4/profile.json',foam_algorithm='rack_4');c=cv2.VideoCapture(str(p));fps=c.get(5);results=[]
 meta=json.loads(p.with_suffix('.json').read_text('utf-8')) if p.with_suffix('.json').exists() else {}
 while len(results)<6:
  ok,f=c.read()
  if not ok:break
  i=len(results);ts=meta.get('timestamps',[]);r=d.process(f,timestamp=ts[i] if i<len(ts) else i/fps,frame_id=i);results.append(r)
 c.release();summary=dict(video=p.name,frames=len(results),counts=dict(collections.Counter(r['state'] for r in results)),registered=sum(r['registration']['status']=='REGISTERED' for r in results),first_ng=results[-1]['first_ng']);print(summary,flush=True);rows.append(dict(summary=summary,frames=results))
Path('tmp/foam_four/probe.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),'utf-8')
