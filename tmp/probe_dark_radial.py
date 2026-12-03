exec(open('tmp/probe_dark_contours.py',encoding='utf-8').read().split('for t')[0])
u,v=41.1,37.7
for r in (4,6,8,10,12,14,16):
 a=np.arange(24)*2*np.pi/24
 z=cv2.remap(p.astype('float32'),(u+r*np.cos(a)).astype('float32')[None,:],(v+r*np.sin(a)).astype('float32')[None,:],cv2.INTER_LINEAR)[0]
 print(r,np.round(np.percentile(z,[10,25,50,75,90]),1))
