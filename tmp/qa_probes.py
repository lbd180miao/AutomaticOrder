import json
from pathlib import Path
from django.test import TestCase
from apps.vision.models import RackLocationRecipe,PlcVisionDefaults
from apps.vision.foam_selection import current_selection
from apps.vision.plc_defaults import get_default_recipe
class Probes(TestCase):
 def test_probes(self):
  self.client.raise_request_exception=False
  rows=[]
  recipe=RackLocationRecipe.objects.create(recipe_name='QA-white',foam_color='white')
  PlcVisionDefaults.objects.create(pk=1,rack_recipe=recipe)
  recipe.delete()
  try: get_default_recipe('rack'); three='accepted'
  except ValueError: three='rejected'
  rows.append({'case':'deleted_default','2d':current_selection(),'3d':three})
  recipe=RackLocationRecipe.objects.create(recipe_name='QA-limits',max_offset_x=10)
  response=self.client.put(f'/vision/api/vision/3d/recipes/{recipe.pk}/',data=json.dumps({'max_offset_x':25}),content_type='application/json')
  recipe.refresh_from_db();rows.append({'case':'detail_put_limit','http':response.status_code,'requested':25,'saved':float(recipe.max_offset_x)})
  response=self.client.get('/vision/api/vision/3d/recipes/',{'layer_no':'bad'})
  rows.append({'case':'invalid_layer_filter','http':response.status_code})
  response=self.client.post('/vision/api/recipes/plc-defaults/',data=json.dumps({'kind':'rack','recipe_id':0}),content_type='application/json')
  rows.append({'case':'clear_default','http':response.status_code,'type':response.get('Content-Type')})
  pages=['/','/devices/status/','/devices/settings/','/devices/plc-config/','/devices/plc-debug/','/devices/plc-mappings/','/devices/alarm-records/','/vision/tasks/','/vision/recipes/','/vision/foam-inspector/','/vision/rack-locator/','/vision/hand-eye/','/vision/history/','/mes/communication/','/mes/records/','/mes/recipe-check/','/production/products/','/production/racks/']
  for url in pages:
   r=self.client.get(url);rows.append({'case':'page','url':url,'http':r.status_code})
  Path('tmp/system_qa_20261125/probes.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
