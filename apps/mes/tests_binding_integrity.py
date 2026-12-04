from unittest.mock import Mock
import gc

from django.test import TestCase

from apps.production.models import Product, Rack
from apps.workflow.models import StationCycle
from .models import LocalBinding
from .binding_service import (_sync_cycle_on_manual_seal, manual_seal_binding,
                              _acquire_seal_lock, _SEAL_LOCKS)


class BindingIntegrityTests(TestCase):
    def test_historical_seal_does_not_modify_latest_cycle(self):
        rack = Rack.objects.create(rack_code='RACK-100')
        old = StationCycle.objects.create(rack=rack, io_state={'active_rack_round': 'old'})
        latest = StationCycle.objects.create(rack=rack, io_state={'active_rack_round': 'new'})
        binding = LocalBinding.objects.create(rack_code=rack.rack_code, rack_round='old',
                                              bound_product_codes=['P-1'])
        _sync_cycle_on_manual_seal(binding, 'BIN-OLD')
        old.refresh_from_db(); latest.refresh_from_db()
        self.assertEqual(old.bin_code, 'BIN-OLD')
        self.assertEqual(latest.io_state, {'active_rack_round': 'new'})
        self.assertEqual(latest.bin_code, '')

    def test_missing_round_does_not_pollute_current_cycle(self):
        cycle = StationCycle.objects.create(io_state={'active_rack_round': 'current'})
        binding = LocalBinding.objects.create(rack_code='RACK-100', rack_round='missing')
        _sync_cycle_on_manual_seal(binding, 'BIN-OLD')
        cycle.refresh_from_db()
        self.assertEqual(cycle.io_state, {'active_rack_round': 'current'})

    def test_failed_mes_bind_preserves_product_rack(self):
        previous = Rack.objects.create(rack_code='RACK-OLD')
        product = Product.objects.create(product_code='P-1', rack=previous)
        binding = LocalBinding.objects.create(rack_code='RACK-100', product_codes=['P-1'], manual_product_codes=['P-1'])
        service = Mock()
        service.get_rack_recipe.return_value = {'success': True, 'hu_qty': 0, 'hu_max_qty': 1}
        service.upload_product_barcode.return_value = {'success': False, 'error': 'rejected'}
        result = manual_seal_binding(binding.pk, mes_service=service)
        self.assertFalse(result['success'])
        product.refresh_from_db()
        self.assertEqual(product.rack_id, previous.pk)
        service.upload_boxing_result.assert_not_called()

    def test_seal_locks_deduplicate_inflight_and_release_memory(self):
        lock = _acquire_seal_lock(987654)
        self.assertIsNotNone(lock)
        self.assertIsNone(_acquire_seal_lock(987654))
        lock.release()
        del lock
        gc.collect()
        self.assertNotIn(987654, _SEAL_LOCKS)


class ManualRecoveryTests(TestCase):
    def test_existing_duplicate_rack_can_add_replacement_and_seal(self):
        from unittest.mock import patch

        other = LocalBinding.objects.create(
            rack_code='RACK-RECOVERY', rack_round='previous',
            product_codes=['OTHER-FAIL'])
        row = LocalBinding.objects.create(
            rack_code='RACK-RECOVERY', rack_round='current',
            product_codes=['OLD-FAIL'], seal_status=LocalBinding.SealStatus.NG)
        with patch('apps.mes.views.MesService') as service_cls:
            response = self.client.post('/mes/api/local-binding/save/', {
                'id': row.pk, 'rack_code': row.rack_code,
                'pending_product_codes': 'NEW-OK',
            }, HTTP_ACCEPT='application/json')
            self.assertEqual(response.status_code, 200, response.content)
            service_cls.assert_not_called()
        row.refresh_from_db()
        self.assertEqual(row.product_codes, ['OLD-FAIL', 'NEW-OK'])
        self.assertEqual(row.manual_pending_codes, ['NEW-OK'])
        service = Mock()
        service.get_rack_recipe.return_value = {'success': True, 'hu_qty': 0, 'hu_max_qty': 1}
        service.upload_product_barcode.return_value = {'success': True, 'hu_qty': 1, 'hu_max_qty': 1}
        service.upload_boxing_result.return_value = {'success': True, 'bin_code': 'BIN-RECOVERY'}
        result = manual_seal_binding(row.pk, mes_service=service)
        self.assertTrue(result['success'], result)
        self.assertEqual([call.args[0] for call in service.upload_product_barcode.call_args_list], ['NEW-OK'])
        service.upload_boxing_result.assert_called_once()
        row.refresh_from_db()
        self.assertEqual(row.seal_status, LocalBinding.SealStatus.OK)
        self.assertEqual(row.product_items[0]['state'], 'failed')
        other.refresh_from_db()
        self.assertEqual(other.product_codes, ['OTHER-FAIL'])
        self.assertEqual(other.seal_status, LocalBinding.SealStatus.UNSEALED)

    def test_new_or_renamed_binding_still_rejects_duplicate_open_rack(self):
        LocalBinding.objects.create(rack_code='RACK-EXISTING')
        row = LocalBinding.objects.create(rack_code='RACK-OTHER')
        for extra in ({}, {'id': row.pk}):
            response = self.client.post('/mes/api/local-binding/save/', {
                **extra, 'rack_code': 'RACK-EXISTING', 'pending_product_codes': 'NEW-OK',
            }, HTTP_ACCEPT='application/json')
            self.assertEqual(response.status_code, 400)
        row.refresh_from_db()
        self.assertEqual(row.rack_code, 'RACK-OTHER')
        self.assertEqual(LocalBinding.objects.count(), 2)

    def test_replacement_cycle_retains_failures_and_seals_only_at_capacity(self):
        from .binding_service import sync_product_bound
        row = sync_product_bound('RACK-RECOVERY', 'recovery:1', 'OLD-FAIL',
                                 {'error': 'MES rejected'}, success=False)
        self.assertEqual(row.product_items[0]['state'], 'failed')
        save_url = '/mes/api/local-binding/save/'
        def add(codes):
            response = self.client.post(save_url, {'id': row.pk, 'rack_code': row.rack_code,
                                        'pending_product_codes': codes}, HTTP_ACCEPT='application/json')
            self.assertEqual(response.status_code, 200)
            row.refresh_from_db()
        add('NEW-FAIL\nNEW-OK')
        self.assertEqual(row.manual_pending_codes, ['NEW-FAIL', 'NEW-OK'])
        self.assertEqual(row.product_items[1]['state'], 'manual')
        service = Mock()
        service.get_rack_recipe.return_value = {'success': True, 'hu_qty': 0, 'hu_max_qty': 2}
        service.upload_product_barcode.side_effect = [
            {'success': False, 'error': 'MES rejected'},
            {'success': True, 'hu_qty': 1, 'hu_max_qty': 2},
        ]
        first = manual_seal_binding(row.pk, mes_service=service)
        self.assertFalse(first['success'])
        service.upload_boxing_result.assert_not_called()
        row.refresh_from_db()
        self.assertEqual(row.product_items[1]['state'], 'manual-failed')
        self.assertEqual(row.bound_product_codes, ['NEW-OK'])
        page = self.client.get('/mes/records/')
        self.assertContains(page, 'is-manual-failed')
        self.assertContains(page, 'is-failed')
        service.get_rack_recipe.return_value = {'success': True, 'hu_qty': 1, 'hu_max_qty': 2}
        shortage = manual_seal_binding(row.pk, mes_service=service)
        self.assertFalse(shortage['success'])
        service.upload_boxing_result.assert_not_called()
        add('REPLACEMENT')
        self.assertIn('OLD-FAIL', row.product_codes)
        self.assertIn('NEW-FAIL', row.product_codes)
        service.upload_product_barcode.side_effect = [{'success': True, 'hu_qty': 2, 'hu_max_qty': 2}]
        service.upload_boxing_result.return_value = {'success': True, 'bin_code': 'BIN-RECOVERY'}
        result = manual_seal_binding(row.pk, mes_service=service)
        self.assertTrue(result['success'])
        self.assertEqual([call.args[0] for call in service.upload_product_barcode.call_args_list],
                         ['NEW-FAIL', 'NEW-OK', 'REPLACEMENT'])
        service.upload_boxing_result.assert_called_once()
        row.refresh_from_db()
        self.assertEqual(row.seal_status, 'OK')
        self.assertEqual(row.product_items[0]['state'], 'failed')
        self.assertEqual(row.product_items[1]['state'], 'manual-failed')
