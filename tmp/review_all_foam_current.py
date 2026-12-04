import sys, json, sqlite3, hashlib, os
from pathlib import Path
from collections import Counter
import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from apps.vision.algorithms.foam_stream import FoamStreamInspector, RecordingWindowDecision
OUT=ROOT/'artifacts/foam_review_20261204'
OUT.mkdir(parents=True,exist_ok=True)
c=sqlite3.connect(f'file:{ROOT / "db.sqlite3"}?mode=ro',uri=True); c.row_factory=sqlite3.Row
d=dict(c.execute('select * from vision_plcvisiondefaults where id=1').fetchone())
rid=d['rack_recipe_id' if d['active_rack_slot']==1 else 'rack_recipe_2_id']
recipe=dict(c.execute('select id,recipe_name,foam_algorithm,foam_color,foam_duration_seconds from vision_racklocationrecipe where id=?',(rid,)).fetchone()); c.close()
profile=Path(os.environ.get('FOAM_FOUR_LAYER_PROFILE') or ROOT/'media/vision/foam_stream_templates/rack4/profile.json')
font=ImageFont.truetype('C:/Windows/Fonts/msyh.ttc',22)
small=ImageFont.truetype('C:/Windows/Fonts/msyh.ttc',17)
names={'NORMAL':'正常','FALLEN':'异常 NG','UNKNOWN':'未确认'}
colors={'NORMAL':(50,200,90),'FALLEN':(255,70,70),'UNKNOWN':(255,190,55)}
def panel(frame,r,title):
    im=Image.fromarray(cv2.cvtColor(cv2.resize(frame,(720,480)),cv2.COLOR_BGR2RGB))
    draw=ImageDraw.Draw(im)
    for side,v in r['sides'].items():
        state=v.get('observation','UNKNOWN')
        if 'polygon' in v:
            pts=[(int(x*720),int(y*480)) for x,y in v['polygon']]
            draw.line(pts+[pts[0]],fill=colors[state],width=3)
            draw.text((max(0,pts[0][0]),max(70,pts[0][1]-25)),('左' if side=='left' else '右')+': '+names[state],font=small,fill=colors[state],stroke_width=1,stroke_fill='black')
    draw.rectangle((0,0,720,66),fill=(22,28,38))
    draw.text((10,4),title,font=font,fill='white')
    draw.text((10,36),f"证据帧 {r['frame_id']+1} / {r['timestamp']:.3f}s  单帧: {names[r['frame_state']]}  确认: {names[r['state']]}",font=small,fill=colors[r['state']])
    return im
cv2.setNumThreads(2)
reports=[]; tiles=[]
for number,path in enumerate(sorted((ROOT/'2d_SDK/pic2/四层料架').glob('*.avi')),1):
    meta=json.loads(path.with_suffix('.json').read_text('utf-8')) if path.with_suffix('.json').exists() else {}
    cap=cv2.VideoCapture(str(path)); fps=cap.get(cv2.CAP_PROP_FPS); total=int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    assert cap.isOpened() and fps>0
    ts=meta.get('timestamps',[])
    assert not ts or len(ts)==total
    detector=FoamStreamInspector(profile,foam_algorithm=recipe['foam_algorithm'],foam_color=recipe['foam_color'])
    full=RecordingWindowDecision(); short=RecordingWindowDecision(); rows=[]; frames=[]
    while True:
        ok,frame=cap.read()
        if not ok:break
        i=len(rows); t=ts[i] if ts else i/fps
        r=detector.process(frame,timestamp=t,frame_id=i)
        rows.append(r); frames.append(cv2.resize(frame,(720,480)))
        full.update(r)
        if t<recipe['foam_duration_seconds']: short.update(r)
    cap.release(); assert len(rows)==total
    a,_=short.finish(); b,_=full.finish()
    time=path.stem.split('_')[3]; stamp=f'{time[:2]}:{time[2:4]}:{time[4:]}'
    summary={'number':number,'video':path.name,'recorded_at':meta.get('triggered_at'),'timestamp_source':'sidecar' if ts else 'fps_estimate','fps':fps,'frames':total,'duration':total/fps,'recipe_window':a,'full_window':b,'single_frame_counts':dict(Counter(r['frame_state'] for r in rows))}
    reports.append(summary)
    (OUT/f'clip_{number:02d}.json').write_text(json.dumps({'summary':summary,'frames':rows},ensure_ascii=False,indent=2),'utf-8')
    tile=Image.new('RGB',(1440,520),(22,28,38))
    tile.paste(panel(frames[a['frame_id']],a,f'{number:02d} | {stamp} | 前2秒：{names[a["state"]]}'),(0,0))
    tile.paste(panel(frames[b['frame_id']],b,f'完整录像：{names[b["state"]]}'),(720,0))
    ImageDraw.Draw(tile).text((12,487),f'共{total}帧 / {total/fps:.2f}秒；单帧统计 {summary["single_frame_counts"]}'+('；时间由帧率估算' if not ts else ''),font=small,fill='white')
    tile.save(OUT/f'clip_{number:02d}.jpg',quality=92); tiles.append(tile)
    # All decoded frames, in order, with truthful observation/confirmation labels.
    sheet=Image.new('RGB',(1440,480*((total+1)//2)),(22,28,38))
    for i,r in enumerate(rows):sheet.paste(panel(frames[i],r,f'{number:02d} | {stamp} | 第{i+1}帧'),((i%2)*720,(i//2)*480))
    sheet.save(OUT/f'all_frames_{number:02d}.jpg',quality=88)
    print(f'{number:02d} {stamp} frames={total} 2s={a["state"]} full={b["state"]}',flush=True)
for start in range(0,len(tiles),5):
    sheet=Image.new('RGB',(1440,520*len(tiles[start:start+5])))
    for j,tile in enumerate(tiles[start:start+5]):sheet.paste(tile,(0,j*520))
    sheet.save(OUT/f'overview_{start//5+1}.jpg',quality=90)
report={'recipe':recipe,'profile':str(profile),'profile_sha256':hashlib.sha256(profile.read_bytes()).hexdigest(),'videos':reports}
(OUT/'summary.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),'utf-8')
html='<meta charset="utf-8"><title>四层泡棉全部视频回放</title><style>body{background:#161c26;color:white;font-family:Microsoft Yahei}img{max-width:100%}a{color:#8bcaff}</style><h1>当前配方：前2秒与完整录像对照</h1><p>绿=正常；红=异常；黄=未确认。每段均完整解码。19号没有时间戳文件，使用视频帧率估算。</p>'
for r in reports:
    n=r['number'];html+=f'<h2>{n:02d} {r["video"]}</h2><img src="clip_{n:02d}.jpg"><p><a href="all_frames_{n:02d}.jpg">查看全部逐帧图片</a> | <a href="clip_{n:02d}.json">逐帧数据</a></p>'
(OUT/'index.html').write_text(html,'utf-8')
print(json.dumps({'2s':dict(Counter(r['recipe_window']['state'] for r in reports)),'full':dict(Counter(r['full_window']['state'] for r in reports)),'frames':sum(r['frames'] for r in reports)}))
