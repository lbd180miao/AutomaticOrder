"""Audit evidence: these tests assert the observed defective behavior."""
import json
from django.test import TestCase, SimpleTestCase, override_settings
from apps.production.models import Product, Rack
from apps.production.services import ProductionService
from apps.mes.services import get_mes_client
from apps.mes.client import SimulatedMesClient


class ProductReproductions(TestCase):
    def test_same_barcode_rebinds_defective_product_to_itself(self):
        rack = Rack.objects.create(rack_code='AUDIT-RACK')
        product = Product.objects.create(product_code='AUDIT-PRODUCT', rack=rack)
        result = ProductionService().mark_product_defective(product.pk, replacement_code=product.product_code)
        product.refresh_from_db()
        self.assertTrue(result['success'])
        self.assertTrue(product.is_defective)
        self.assertEqual(product.replaced_by_id, product.pk)
        self.assertEqual(product.rack_id, rack.pk)

    def test_numeric_barcode_marks_unrelated_primary_key(self):
        wrong = Product.objects.create(pk=12345, product_code='OTHER-PRODUCT')
        intended = Product.objects.create(product_code='12345')
        response = self.client.post('/production/api/product/defective/',
                                    json.dumps({'product_code': '12345'}),
                                    content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        wrong.refresh_from_db()
        intended.refresh_from_db()
        self.assertTrue(wrong.is_defective)
        self.assertFalse(intended.is_defective)


class MesReproductions(SimpleTestCase):
    @override_settings(MES_GATEWAY_ENABLED=False, AUTOMATIC_ORDER={
        'USE_SIMULATED_DEVICES': False, 'MES_BASE_URL': ''})
    def test_missing_url_silently_reports_simulated_binding_and_seal_success(self):
        client = get_mes_client()
        self.assertIsInstance(client, SimulatedMesClient)
        self.assertTrue(client.upload_product_barcode('AUDIT-PRODUCT', 'AUDIT-RACK')['success'])
        self.assertTrue(client.upload_boxing_result({'rack_code': 'AUDIT-RACK'})['success'])
