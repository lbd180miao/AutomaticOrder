import cv2,numpy as np
from apps.vision.algorithms.rivet_vendor.rivet_test import read_image
im=read_image('3d_SDK/pic1/2026-12-01_18-06-58_891255_1/image2d.png',0)
cv2.imwrite('tmp/dark_rivet_zoom.png',cv2.resize(im[270:320,1305:1370],None,fx=6,fy=6))
for t in range(30,221,5):
 patch=im[245:330,1255:1394]
 cs,hs=cv2.findContours((patch>t).astype('uint8'),cv2.RETR_CCOMP,cv2.CHAIN_APPROX_NONE)
 for i,c in enumerate(cs):
  if hs[0,i,3]!=-1 or len(c)<12:continue
  area=cv2.contourArea(c);per=cv2.arcLength(c,True)
  if not 40<area<1500 or 4*np.pi*area/per**2<.5:continue
  (u,v),(a,b),ang=cv2.fitEllipse(c)
  if not 65<u<100 or not 35<v<65:continue
  child=hs[0,i,2]
  print(t,round(u+1255,1),round(v+245,1),np.round([a,b],1),round(4*np.pi*area/per**2,2),child, cv2.contourArea(cs[child]) if child>=0 else '')
