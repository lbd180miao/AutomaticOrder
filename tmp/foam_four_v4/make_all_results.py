from pathlib import Path
import json,cv2,sys
sys.path.insert(0,'D:/workspace2/AutomaticOrder')
from apps.vision.algorithms.foam_stream import frame_observation
from PIL import Image,ImageDraw,ImageFont
root=Path('D:/workspace2/AutomaticOrder');results=root/'tmp/foam_four_current/replay';out=root/'artifacts/foam_four_current_results';out.mkdir(parents=True,exist_ok=True)
summary=json.loads((results/'summary.json').read_text('utf-8'))
font=ImageFont.truetype('C:/Windows/Fonts/msyhbd.ttc',23);small=ImageFont.truetype('C:/Windows/Fonts/msyh.ttc',18)
label={'NORMAL':'OK','FALLEN':'NG','UNKNOWN':'未确认'};colors={'NORMAL':'#38e480','FALLEN':'#ff6464','UNKNOWN':'#ffd166'}
for page in range(4):
 canvas=Image.new('RGB',(1440,5*398+92),'#151a22');draw=ImageDraw.Draw(canvas)
 draw.text((18,12),f'四层料架 当前检测结果  |  视频 {page*5+1:02d}–{page*5+5:02d}',font=font,fill='white')
 draw.text((18,49),'每行一段视频：首帧 / 中间帧 / 末帧。单帧：OK / NG / 未确认；整段依据多帧，出画或定位失败不判OK。',font=small,fill='#cbd3df')
 for row,v in enumerate(summary['videos'][page*5:page*5+5]):
  n=page*5+row+1;y=92+row*398;record=json.loads((results/(Path(v['video']).stem+'.json')).read_text('utf-8'));frames=record['frames'];state=v['window_state'];time=v['video'].split('_')[3]
  draw.text((14,y+7),f'{n:02d}  视频 {time[:2]}:{time[2:4]}:{time[4:]}  |  整段：{label[state]}',font=font,fill=colors[state])
  capture=cv2.VideoCapture(str(root/'2d_SDK/pic2/四层料架'/v['video']))
  for col,index in enumerate([0,len(frames)//2,len(frames)-1]):
   capture.set(cv2.CAP_PROP_POS_FRAMES,index);ok,frame=capture.read()
   if not ok:raise RuntimeError(v['video'])
   tile=Image.fromarray(cv2.cvtColor(cv2.resize(frame,(478,318)),cv2.COLOR_BGR2RGB));r=frames[index];visual=r['frame_state'];td=ImageDraw.Draw(tile)
   for side,s in r['sides'].items():
    if 'polygon' in s:
     pts=[(round(x*478),round(y*318)) for x,y in s['polygon']];td.line(pts+[pts[0]],fill=colors[s['observation']],width=2)
   x=col*480;canvas.paste(tile,(x,y+44));draw.rectangle((x,y+44,x+478,y+77),fill='#202630')
   draw.text((x+8,y+48),f'帧 {index}/{len(frames)-1} | 单帧 {label[visual]} | 确认 {label[r["state"]]}',font=small,fill=colors[visual])
   sides=[]
   for side,name in [('left','左'),('right','右')]:
    s=r['sides'][side];text=label[s['observation']]
    if s['observation']=='FALLEN' and s.get('defect_type')=='MISSING':text+='（缺棉）'
    sides.append(name+'：'+text)
   draw.text((x+8,y+368),'   '.join(sides),font=small,fill='#dce3ed')
  capture.release()
 canvas.save(out/f'results_{page*5+1:02d}_{page*5+5:02d}.jpg',quality=94)
 print(out/f'results_{page*5+1:02d}_{page*5+5:02d}.jpg',flush=True)
