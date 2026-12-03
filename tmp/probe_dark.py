exec(open('tmp/diagnose_target_rivet.py',encoding='utf-8').read().split('for roi in')[0])
from apps.vision.rack_rivet_detection import _annular_heads
x,y,w,h=1165,595,75,75
patch=im[y:y+h,x:x+w]
for clip in (2,4,8,16):
 enh=cv2.createCLAHE(clipLimit=clip,tileGridSize=(3,3)).apply(patch)
 print(clip,_annular_heads(enh,(0,0,w,h),4,20),detect_image(enh,(0,0,w,h))[0])
