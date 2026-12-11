"""Read-only, round-scoped operator view; never derives bindings from live codes."""
import json
import time
from pathlib import Path

from django.conf import settings


def enabled():
    import sys
    import param_storage
    build_role = getattr(sys, '_automatic_order_build_role', None)
    if build_role in ('agv', 'external'):
        return build_role == 'agv'
    path = param_storage.resolve_deployment_file(
        getattr(settings, 'DATA_DIR', None),
        base_dir=getattr(settings, 'BASE_DIR', None),
    )
    if path is not None:
        return json.loads(path.read_text(encoding='utf-8-sig')).get('role') == 'agv'
    return True  # Development / standalone AGV checkout.


def local_snapshot():
    from apps.mes.models import LocalBinding, PkgTypeMapping
    from apps.mes.rack_types import layer_count
    from apps.workflow.models import StationCycle

    cycle = StationCycle.objects.order_by('-pk').only('io_state').first()
    observed = (cycle.io_state or {}).get('listener_inputs', {}) if cycle else {}
    racks = []
    for slot, field in ((1, 'rack_barcode'), (2, 'rack_barcode_2')):
        # The listener persists the accepted round before MES processing. Never
        # fall back to an older binding when the new round is still queued.
        round_id = observed.get(f'process_round_{slot}', observed.get(field + '_round', ''))
        code = observed.get(f'process_code_{slot}', observed.get(field, ''))
        binding = LocalBinding.objects.filter(rack_round=round_id).order_by('-pk').first() if round_id else None
        pkg_type_code = binding.mes_pkg_type_code if binding and binding.rack_code else ''
        mapping = PkgTypeMapping.objects.filter(pkg_type_code=pkg_type_code).first() if pkg_type_code else None
        layers = layer_count(mapping.rack_type) if mapping else None
        type_label = str(layers) if layers else pkg_type_code
        products = list(binding.product_items) if binding else []
        # Show accepted scans immediately, including rack-less scans still queued
        # for local staging. Binding status remains owned by the stored record.
        accepted = observed.get(f'process_products_{slot}', {})
        if round_id and accepted.get('round') == round_id:
            known = {item['code'] for item in products}
            for product in accepted.get('codes', []):
                if product not in known:
                    products.append({'code': product, 'bound': False})
                    known.add(product)
        racks.append({
            'slot': slot,
            'round': binding.rack_round if binding else round_id,
            'rack_code': binding.rack_code if binding else code,
            'mes_pkg_type_code': pkg_type_code,
            'rack_type_label': type_label,
            'working': bool(observed.get('rack_working_2' if slot == 2 else 'rack_working')),
            'products': products,
            'mes_hu_qty': binding.mes_hu_qty if binding else None,
            'mes_hu_max_qty': binding.mes_hu_max_qty if binding else None,
            'product_errors': ((cycle.io_state or {}).get('product_binding_errors', {}).get(round_id, {})
                               if cycle else {}),
            'seal_status': binding.seal_status if binding else 'UNSEALED',
            'error': binding.seal_error if binding else '',
        })
    return {'racks': racks, 'unassigned_products': observed.get('unassigned_products', []), 'barcodes': {
        'product_barcode': observed.get('product_barcode', ''),
        'rack_barcode': racks[0]['rack_code'],
        'rack_barcode_2': racks[1]['rack_code'],
    }, 'updated_at': time.time(), 'source': 'local'}


def inspection_snapshot(sample, fresh):
    """One display snapshot; live observations never create business bindings."""
    data = local_snapshot()
    values = sample.get('values', {})
    for name in data['barcodes']:
        # Retain the last actual reading across transport/decode errors.
        data['barcodes'][name] = values.get(name) or ''
    for rack in data['racks']:
        suffix = '_2' if rack['slot'] == 2 else ''
        code = data['barcodes']['rack_barcode' + suffix]
        if code != rack['rack_code']:
            # A newly observed rack must never inherit the previous rack's list.
            rack.update(rack_code=code, round='', products=[], seal_status='UNSEALED', error='',
                        mes_hu_qty=None, mes_hu_max_qty=None,
                        mes_pkg_type_code='', rack_type_label='')
        rack['working'] = values.get('rack_working' + suffix) if fresh else None
    data['stale'] = not fresh
    return data


def snapshot():
    data = local_snapshot()
    from apps.workflow.listener import listener_running, input_status
    sample = input_status()
    data['stale'] = not (listener_running() and sample.get('sampled_at') and
                         time.monotonic() - sample['sampled_at'] <= 10 and not sample.get('error'))
    return data
