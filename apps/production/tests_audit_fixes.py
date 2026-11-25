import json
from unittest.mock import patch

from django.test import TestCase, SimpleTestCase, override_settings
from apps.mes.client import HttpMesClient, SimulatedMesClient
from apps.mes.services import get_mes_client, describe_mes_runtime, MesService
from apps.mes.models import MesRecord
from .models import Product, Rack, RackRecipe
from .services import ProductionService


class ProductFixTests(TestCase):
    def post(self, payload):
        return self.client.post('/production/api/product/defective/',
                                json.dumps(payload), content_type='application/json')

    def test_numeric_barcode_does_not_select_primary_key(self):
        wrong = Product.objects.create(pk=12345, product_code='OTHER')
        target = Product.objects.create(product_code='12345')
        self.assertEqual(self.post({'product_code': '12345'}).status_code, 200)
        wrong.refresh_from_db()
        target.refresh_from_db()
        self.assertFalse(wrong.is_defective)
        self.assertTrue(target.is_defective)

    def test_leading_zero_barcode_and_string_id(self):
        product = Product.objects.create(product_code='0012345')
        self.assertEqual(self.post({'product_code': '0012345'}).status_code, 200)
        other = Product.objects.create(product_code='OTHER')
        self.assertEqual(self.post({'product_id': str(other.pk)}).status_code, 200)
        other.refresh_from_db()
        self.assertTrue(other.is_defective)

    def test_bad_identifiers_return_client_error(self):
        for value in (True, 1.5, 'x', -1, 0, 10**30, '1' * 5000, [], {}):
            with self.subTest(value=value):
                self.assertEqual(self.post({'product_id': value}).status_code, 400)
        for payload in ([], {'product_code': 123}, {'product_code': 'MISSING'}):
            self.assertEqual(self.post(payload).status_code, 400)

    def test_self_replacement_leaves_original_unchanged(self):
        rack = Rack.objects.create(rack_code='RACK')
        product = Product.objects.create(product_code='PRODUCT', rack=rack)
        bound_at = product.bound_at
        response = self.post({'product_id': product.pk, 'replacement_code': ' PRODUCT '})
        self.assertEqual(response.status_code, 400)
        product.refresh_from_db()
        self.assertFalse(product.is_defective)
        self.assertEqual(product.rack_id, rack.pk)
        self.assertEqual(product.bound_at, bound_at)
        self.assertIsNone(product.replaced_by_id)

    def test_valid_replacement_and_invalid_replacement_rollback(self):
        rack = Rack.objects.create(rack_code='RACK')
        product = Product.objects.create(product_code='PRODUCT', rack=rack)
        defective = Product.objects.create(product_code='BAD', is_defective=True)
        with self.assertRaises(ValueError):
            ProductionService().mark_product_defective(product.pk, replacement_code=defective.product_code)
        product.refresh_from_db()
        self.assertFalse(product.is_defective)
        self.assertEqual(product.rack_id, rack.pk)
        result = ProductionService().mark_product_defective(product.pk, replacement_code='NEW')
        product.refresh_from_db()
        self.assertTrue(product.is_defective)
        self.assertIsNone(product.rack_id)
        self.assertEqual(product.replaced_by_id, result['replacement_product'].pk)
        self.assertEqual(result['replacement_product'].rack_id, rack.pk)

    def test_missing_mes_configuration_is_recorded_as_failure(self):
        with override_settings(MES_GATEWAY_ENABLED=False, AUTOMATIC_ORDER={}):
            result = MesService().upload_product_barcode('PRODUCT', 'RACK')
        self.assertFalse(result['success'])
        self.assertFalse(MesRecord.objects.get().success)

    def test_legacy_recipe_relation_is_readable_and_protected(self):
        from apps.vision.models import RackLocationRecipe
        from django.db.models.deletion import ProtectedError
        vision = RackLocationRecipe.objects.create(recipe_name='AUDIT')
        recipe = RackRecipe.objects.create(recipe_code='AUDIT', rack_location_recipe=vision)
        recipe.refresh_from_db()
        self.assertEqual(recipe.rack_location_recipe_id, vision.pk)
        with self.assertRaises(ProtectedError):
            vision.delete()


class MesConfigurationTests(SimpleTestCase):
    def test_invalid_real_configuration_never_calls_network_or_succeeds(self):
        for address in ('', 'bad', 'http://', 'http://host:bad', 'http://host:99999', None):
            with self.subTest(address=address), override_settings(
                MES_GATEWAY_ENABLED=False, AUTOMATIC_ORDER={
                    'USE_SIMULATED_DEVICES': False, 'MES_BASE_URL': address}), patch(
                        'requests.Session.request', side_effect=AssertionError('Network access')):
                client = get_mes_client()
                for method, args in (
                    ('get_rack_recipe', ('RACK',)),
                    ('upload_product_barcode', ('PRODUCT', 'RACK')),
                    ('upload_boxing_result', ({'rack_code': 'RACK'},)),
                    ('upload_vision_result', ({},)), ('upload_alarm', ({},)),
                ):
                    self.assertFalse(getattr(client, method)(*args)['success'])
                self.assertEqual(describe_mes_runtime()['mode'], 'unconfigured')

    def test_explicit_simulation_and_valid_direct_configuration(self):
        with override_settings(MES_GATEWAY_ENABLED=False, AUTOMATIC_ORDER={'USE_SIMULATED_DEVICES': True}):
            self.assertIsInstance(get_mes_client(), SimulatedMesClient)
        with override_settings(MES_GATEWAY_ENABLED=False, AUTOMATIC_ORDER={'MES_BASE_URL': 'http://localhost:8080'}):
            self.assertIsInstance(get_mes_client(), HttpMesClient)

    def test_gateway_still_takes_precedence_over_simulation(self):
        from apps.mes.remote_client import RemoteMesClient
        with override_settings(MES_GATEWAY_ENABLED=True, AUTOMATIC_ORDER={'USE_SIMULATED_DEVICES': True}):
            self.assertIsInstance(get_mes_client(), RemoteMesClient)
