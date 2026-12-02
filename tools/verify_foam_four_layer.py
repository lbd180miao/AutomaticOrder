"""Replay four-layer mixed/partially labelled videos without camera/PLC access.

The report separates teaching clips from other clips. Labels were corrected after a false pass: clip 6 right side is missing.
Other clips require individual review; do not infer dataset accuracy.
"""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys
import cv2

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from apps.vision.algorithms.foam_stream import FoamStreamInspector, FourLayerWindowDecision, annotate


def replay(source, profile, output):
    output.mkdir(parents=True, exist_ok=True)
    config=json.loads(profile.read_text(encoding='utf-8'))
    teaching=set(config.get('teaching',{}).get('clip_numbers',[]))
    # Infer additional reviewed source frames added after the original teaching batch.
    for view in config.get('views', []):
        pieces=Path(view['image']).stem.split('_')
        if len(pieces)>1 and pieces[1].isdigit():
            teaching.add(int(pieces[1]))
    report=[]
    tiles=[]
    for number, path in enumerate(sorted(source.glob('*.avi')),1):
        detector=FoamStreamInspector(profile,foam_algorithm='rack_4')
        window=FourLayerWindowDecision()
        capture=cv2.VideoCapture(str(path))
        if not capture.isOpened():raise ValueError(f'Cannot decode {path}')
        expected_frames=int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
        fps=capture.get(cv2.CAP_PROP_FPS)
        if not fps>0:raise ValueError(f'Invalid FPS {path}')
        metadata=json.loads(path.with_suffix('.json').read_text(encoding='utf-8')) if path.with_suffix('.json').exists() else {}
        timestamps=metadata.get('timestamps',[])
        rows=[]
        evidence={}
        try:
            while True:
                ok,frame=capture.read()
                if not ok:break
                index=len(rows)
                result=detector.process(frame,timestamp=timestamps[index] if index<len(timestamps) else index/fps,frame_id=index)
                rows.append(result)
                window.update(result)
                if result['state'] in ('NORMAL','FALLEN') or index==0:
                    evidence[result['state']]=annotate(cv2.resize(frame,(600,400)),result)
        finally:capture.release()
        if len(rows)!=expected_frames or not rows:raise ValueError(f'Incomplete video {path}: {len(rows)}/{expected_frames}')
        verdict,_=window.finish()
        summary={'video':path.name,'frames':len(rows),'teaching_clip':number in teaching,
            'window_state':verdict['state'],'single_frame_states':dict(Counter(r['frame_state'] for r in rows)),'frame_states':dict(Counter(r['state'] for r in rows)),
            'registered_frames':sum(r['registration']['status']=='REGISTERED' for r in rows),
            'first_ng':rows[-1]['first_ng'], 'defects':{side:data.get('defect_type') for side,data in verdict.get('sides',{}).items()},'mean_algorithm_ms':round(sum(r['elapsed_ms'] for r in rows)/len(rows),2),
            'timestamps_source':'sidecar' if timestamps else 'recorded_fps', 'window':verdict['window']}
        (output/(path.stem+'.json')).write_text(json.dumps({'summary':summary,'frames':rows},ensure_ascii=False,indent=2),encoding='utf-8')
        thumb=evidence.get(verdict['state'],evidence.get('UNKNOWN'))
        cv2.putText(thumb,f'Clip {number:02d}: {verdict["state"]}',(8,390),cv2.FONT_HERSHEY_SIMPLEX,.7,(0,200,255),2)
        cv2.imencode('.jpg',thumb)[1].tofile(str(output/f'clip_{number:02d}.jpg'))
        tiles.append(thumb)
        report.append(summary)
        print(json.dumps(summary,ensure_ascii=False),flush=True)
    result={'profile_sha256':hashlib.sha256(profile.read_bytes()).hexdigest(),
        'label_correction':config.get('label_correction',{}),
        'scope':'Mixed samples: clip 6 right missing confirmed by user. Other video-level labels require review; no accuracy claim.',
        'videos':report}
    (output/'summary.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    import numpy as np
    for start in range(0,len(tiles),10):
        group=tiles[start:start+10]
        if len(group)%2:group.append(np.zeros_like(group[0]))
        sheet=np.vstack([np.hstack(group[j:j+2]) for j in range(0,len(group),2)])
        cv2.imencode('.jpg',sheet)[1].tofile(str(output/f'overview_{start//10+1}.jpg'))
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path,default=ROOT/'2d_SDK/pic2/四层料架')
    parser.add_argument('--profile',type=Path,default=ROOT/'media/vision/foam_stream_templates/rack4/profile.json')
    parser.add_argument('--output',type=Path,default=ROOT/'tmp/foam_four/verified')
    args=parser.parse_args();cv2.setNumThreads(2)
    replay(args.source,args.profile,args.output)
