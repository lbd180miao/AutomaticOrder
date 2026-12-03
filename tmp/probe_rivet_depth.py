exec(open('tmp/diagnose_target_rivet.py',encoding='utf-8').read().split('for roi in')[0])
from apps.vision.algorithms.rivet_vendor import rivet_test as rt
for u,v,r in [(321.4631,651.685,12.5753),(1206.1864,632.7329,11.6413)]:
 print('CENTER',u,v)
 for ratio in (.25,.35,.45,.55,.65,.8,1.):
  m=rt.measure(cloud,dict(u=u,v=v,radius_px=r),radius_ratio=ratio)
  print(ratio,{k:m.get(k) for k in ('status','valid_count','sample_count','depth_spread_mm','z_mean_mm','center_surrounded')})
 yy,xx=np.indices(im.shape); dist=np.hypot(xx-u,yy-v); good=np.isfinite(cloud).all(2)&(cloud[:,:,2]>0)
 for rad in (15,20,30,40,60):
  z=cloud[:,:,2][good&(dist<rad)]
  print('near',rad,len(z),np.percentile(z,[10,50,90]).tolist() if len(z) else [])
