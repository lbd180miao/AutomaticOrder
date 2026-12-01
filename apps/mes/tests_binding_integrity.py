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
        binding = LocalBinding.objects.create(rack_code='RACK-100', product_codes=['P-1'])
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
