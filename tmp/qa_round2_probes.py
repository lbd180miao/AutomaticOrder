import json,tempfile
from pathlib import Path
from unittest.mock import Mock,patch
from django.test import TestCase,override_settings
from apps.vision.models import RackLocationRecipe,PlcVisionDefaults
from apps.vision.foam_live import LiveFoamRuntime,start_automatic
from apps.devices.plc_position_debug import ownership
class RoundTwo(TestCase):
 def test_observations(self):
  rows=[]
  recipe=RackLocationRecipe.objects.create(recipe_name='qa-default')
  PlcVisionDefaults.objects.create(pk=1,rack_recipe=recipe)
  response=self.client.post('/vision/api/recipes/plc-defaults/',data=json.dumps({'kind':'rack'}),content_type='application/json')
  rows.append({'case':'missing_recipe_id','http':response.status_code,'saved_default':PlcVisionDefaults.objects.get(pk=1).rack_recipe_id})
  with tempfile.TemporaryDirectory() as folder,override_settings(DATA_DIR=folder,FOAM_STREAM_AUTO_START=True):
   live=LiveFoamRuntime()
   with patch('apps.vision.foam_live.runtime',live),patch.object(live,'_audit'):
    start_automatic()
    self.client.post('/vision/api/recipes/plc-defaults/',data=json.dumps({'kind':'rack','recipe_id':recipe.pk}),content_type='application/json')
    rows.append({'case':'select_after_startup_failure','threads':len(live.threads),'running':live.status()['running'],'error':live.error})
   with ownership() as (state,save):state['foam_manual']=True;state['foam_debug_recipe_id']=recipe.pk;save()
   with patch.object(live,'start',side_effect=RuntimeError('camera unavailable')),patch.object(live,'_audit'):
    try:live.set_manual(False)
    except RuntimeError as exc:message=str(exc)
    rows.append({'case':'exit_manual_while_camera_unavailable','manual_after':live.manual_status(),'error':message})
  # A stopped runtime with no default also reproduces the stuck manual flag,
  # without injected camera exceptions or hardware access.
  PlcVisionDefaults.objects.filter(pk=1).update(rack_recipe=None)
  with tempfile.TemporaryDirectory() as folder,override_settings(DATA_DIR=folder):
   live=LiveFoamRuntime()
   with ownership() as (state,save):state['foam_manual']=True;save()
   try:live.set_manual(False)
   except ValueError as exc:message=str(exc)
   rows.append({'case':'exit_stopped_manual_without_default','manual_after':live.manual_status(),'error':message})
  self.client.raise_request_exception=False
  for payload in [{'action':'select_recipe','recipe_id':{}},{'action':'enter_manual','recipe_id':[]}]:
   r=self.client.post('/vision/api/foam/stream/live/control/',data=json.dumps(payload),content_type='application/json')
   rows.append({'case':'malformed_debug_recipe','http':r.status_code})
  for url in ['/','/devices/status/','/devices/settings/','/devices/plc-config/','/devices/plc-debug/','/devices/plc-mappings/','/devices/alarm-records/','/vision/tasks/','/vision/recipes/','/vision/foam-inspector/','/vision/rack-locator/','/vision/hand-eye/','/vision/history/','/mes/communication/','/mes/records/','/mes/recipe-check/','/production/products/','/production/racks/']:
   response=self.client.get(url);rows.append({'case':'page','url':url,'http':response.status_code})
  Path('tmp/system_qa_round2/probes.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
