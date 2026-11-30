"""Local UI preview; hardware listeners and retention jobs are not started."""
import os
import sys
from pathlib import Path
root=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root))
os.chdir(root)
os.environ['DJANGO_SETTINGS_MODULE']='AutomaticOrder.settings'
os.environ['PLC_LISTENER_AUTO_START']='false'
os.environ['FOAM_STREAM_AUTO_START']='false'
os.environ['RVC_CAMERA_AUTO_START']='false'
from django.conf import settings
# Local preview should reflect template edits without process restarts.
for template in settings.TEMPLATES:
    template['APP_DIRS'] = False
    template['OPTIONS']['loaders'] = ['django.template.loaders.filesystem.Loader', 'django.template.loaders.app_directories.Loader']
from django.core.wsgi import get_wsgi_application
from django.contrib.staticfiles.handlers import StaticFilesHandler
from waitress import serve
serve(StaticFilesHandler(get_wsgi_application()),host='127.0.0.1',port=8082,threads=4)
