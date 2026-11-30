import os,sys,json,socket,unittest
from pathlib import Path
root=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root));os.chdir(root)
scratch=root/'tmp'/'system_qa_20261125';scratch.mkdir(exist_ok=True)
for key,value in {'DJANGO_SETTINGS_MODULE':'AutomaticOrder.settings','AUTOMATIC_ORDER_DATA_DIR':str(scratch),'DJANGO_MEDIA_ROOT':str(scratch/'media'),'DJANGO_DATABASE_PATH':str(scratch/'db.sqlite3'),'PLC_LISTENER_AUTO_START':'false','FOAM_STREAM_AUTO_START':'false','RVC_CAMERA_AUTO_START':'false','DM_CAMERA_AUTO_CONNECT':'false','MES_GATEWAY_ENABLED':'false','FOAM_STREAM_PROFILE':str(root/'media/vision/foam_stream_templates/pic2/profile.json')}.items():os.environ[key]=value
original_connect=socket.socket.connect
original_connect_ex=socket.socket.connect_ex
def guard_connect(sock,address):
    if isinstance(address,tuple) and address[0] not in ('127.0.0.1','localhost','::1'):
        raise RuntimeError('QA blocked external network: '+str(address[0]))
    return original_connect(sock,address)
def guard_connect_ex(sock,address):
    if isinstance(address,tuple) and address[0] not in ('127.0.0.1','localhost','::1'):
        raise RuntimeError('QA blocked external network: '+str(address[0]))
    return original_connect_ex(sock,address)
socket.socket.connect=guard_connect;socket.socket.connect_ex=guard_connect_ex
import django
django.setup()
from django.test.runner import DiscoverRunner
class Result(unittest.TextTestResult):
    def stopTestRun(self):
        super().stopTestRun()
        (scratch/'results.json').write_text(json.dumps({'run':self.testsRun,'failures':[(str(t),err) for t,err in self.failures],'errors':[(str(t),err) for t,err in self.errors],'skipped':[(str(t),why) for t,why in self.skipped]},ensure_ascii=False,indent=2),encoding='utf-8')
class Runner(DiscoverRunner):
    def get_resultclass(self):return Result
raise SystemExit(bool(Runner(verbosity=2,interactive=False).run_tests(sys.argv[1:] or ['apps','tests'])))
