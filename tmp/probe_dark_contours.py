exec(open('tmp/probe_dark.py',encoding='utf-8').read().split('for clip')[0])
p=cv2.GaussianBlur(patch,(3,3),0)
print(np.percentile(p,[0,10,50,90,100]))
for t in range(25,100,3):
 cs,_=cv2.findContours((p<t).astype('uint8'),cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_NONE)
 for c in cs:
  if len(c)<12:continue
  (u,v),(a,b),ang=cv2.fitEllipse(c)
  if 20<u<55 and 20<v<55 and 6<a<30 and 6<b<30: print(t,(u,v),(a,b),cv2.contourArea(c))
