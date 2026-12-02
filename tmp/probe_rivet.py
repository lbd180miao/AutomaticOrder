import cv2, numpy as np
from apps.vision.algorithms.rivet_vendor.rivet_test import read_image
im=read_image('3d_SDK/pic1/2026-12-01_18-06-58_891255_1/image2d.png',0)
for t in (70,100,130,160,190,220):
 contours,hier=cv2.findContours((im>t).astype('uint8'),cv2.RETR_CCOMP,cv2.CHAIN_APPROX_NONE)
 rows=[]
 for i,c in enumerate(contours):
  if hier[0,i,3]!=-1 or len(c)<12: continue
  area=cv2.contourArea(c); per=cv2.arcLength(c,True)
  if not 40<area<1500 or 4*np.pi*area/per**2<.7: continue
  (u,v),(a,b),angle=cv2.fitEllipse(c)
  if min(a,b)/max(a,b)<.75: continue
  if not 4< (a+b)/4 <20: continue
  if 200<v<550: rows.append((round(u,1),round(v,1),round((a+b)/4,1),hier[0,i,2]))
 print(t,rows)
