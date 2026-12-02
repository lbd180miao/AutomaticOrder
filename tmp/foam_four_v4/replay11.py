from pathlib import Path
import sys,cv2,json
from PIL import Image,ImageDraw,ImageFont
sys.path.insert(0,str(Path.cwd()))
from apps.vision.algorithms.foam_stream import FoamStreamInspector,FourLayerWindowDecision
cv2.setNumThreads(2);p=sorted(Path('2d_SDK/pic2/四层料架').glob('*.avi'))[10];ts=json.loads(p.with_suffix('.json').read_text('utf-8'))['timestamps'];c=cv2.VideoCapture(str(p));d=FoamStreamInspector('media/vision/foam_stream_templates/rack4/profile.json',foam_algorithm='rack_4');window=FourLayerWindowDecision();rows=[];images={}
while True:
 ok,f=c.read()
 if not ok:break
 i=len(rows);r=d.process(f,timestamp=ts[i],frame_id=i);rows.append(r);window.update(r)
 if i in (0,12,24):images[i]=cv2.resize(f,(600,400))
c.release();verdict,_=window.finish();out=Path('artifacts/foam_four_clip11_updated');out.mkdir(parents=True,exist_ok=True);(out/'results.json').write_text(json.dumps({'video':p.name,'window':verdict,'frames':rows},ensure_ascii=False,indent=2),'utf-8')
font=ImageFont.truetype('C:/Windows/Fonts/msyhbd.ttc',24);small=ImageFont.truetype('C:/Windows/Fonts/msyh.ttc',20);labels={'NORMAL':'OK','FALLEN':'NG','UNKNOWN':'未确认'};colors={'NORMAL':'#38e480','FALLEN':'#ff6464','UNKNOWN':'#ffd166'}
canvas=Image.new('RGB',(1800,505),'#151a22');dr=ImageDraw.Draw(canvas);dr.text((12,10),'第11段 16:41:17 | 整段：'+labels[verdict['state']]+' | 首帧 / 中间帧 / 末帧',font=font,fill='white')
for col,i in enumerate([0,12,24]):
 r=rows[i];im=Image.fromarray(cv2.cvtColor(images[i],cv2.COLOR_BGR2RGB));di=ImageDraw.Draw(im)
 for side,s in r['sides'].items():
  if 'polygon' in s:
   pts=[(round(x*600),round(y*400)) for x,y in s['polygon']];di.line(pts+[pts[0]],fill=colors[s['observation']],width=3)
 canvas.paste(im,(col*600,85));dr.text((col*600+8,52),f'帧 {i}/24 | 单帧 {labels[r["frame_state"]]} | 确认 {labels[r["state"]]}',font=small,fill=colors[r['frame_state']])
canvas.save(out/'clip11_results.jpg',quality=95);print('frames',len(rows),'window',verdict['state'],'samples',[(i,rows[i]['frame_state']) for i in [0,12,24]])
