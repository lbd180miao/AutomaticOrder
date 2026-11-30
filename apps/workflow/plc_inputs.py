"""Snapshot-based routing for two alternating racks; input bits are PLC-owned."""
from django.utils import timezone
from uuid import uuid4

TRIGGERS = ('scan_complete', 'position_trigger', 'boxing_trigger',
            'boxing_trigger_2', 'rack_working', 'rack_working_2')


def valid_barcode(value):
    return bool(value) and value.casefold() != 'noread'


def collect_events(observed, samples, *, initialize=False):
    events, messages = [], []
    if 'scan_complete' not in observed:
        # A pending value from the old string-change contract is not a scan event.
        observed['product_pending'] = False
        observed.pop('product_scan_at', None)
        observed.pop('product_scan_id', None)
    if initialize:
        for name in TRIGGERS:
            observed[name] = bool(samples[0].get(name))
    for sample in samples:
        now = timezone.now().isoformat()
        working = [slot for slot, key in ((1, 'rack_working'), (2, 'rack_working_2')) if sample.get(key)]
        if working:
            observed['vision_rack_slot'] = working[0] if len(working) == 1 else 0

        for slot, field in ((1, 'rack_barcode'), (2, 'rack_barcode_2')):
            code = str(sample.get(field) or '').strip()
            if valid_barcode(code) and code != observed.get(field):
                observed[field] = code
                observed[field + '_round'] = now + ':' + str(slot)
                events.append({'trigger': 'rack_trigger', 'consumed': True,
                                   'accepted_at': observed[field + '_round'].rsplit(':', 1)[0],
                                   'data': {'rack_barcode': code, 'rack_slot': slot,
                                            'rack_round': observed[field + '_round']}})
                messages.append(('rack', f'AGV 从 PLC 读到料框{slot}码：{code or "空"}；有效新码进入 MES 查询队列'))
        if sample.get('scan_complete') and observed.get('scan_complete') is False:
            product = str(sample.get('product_barcode') or '').strip()
            observed['product_barcode'] = product
            observed['product_scan_at'] = now
            observed['product_scan_id'] = uuid4().hex
            observed['product_pending'] = valid_barcode(product)
            messages.append(('mes', f'扫码完成 22.0 0→1，读取本次产品条码：{product or "空"}'
                             + ('；等待料箱工作信号' if valid_barcode(product) else '；无效条码，等待重新扫码')))
        product = observed.get('product_barcode', '')
        simultaneous_work = all(sample.get(name) and observed.get(name) is False
                                for name in ('rack_working', 'rack_working_2'))
        for name in TRIGGERS:
            value = bool(sample.get(name))
            rising = value and observed.get(name) is False
            observed[name] = value
            if name == 'scan_complete':
                continue
            if not rising:
                continue
            data = {}
            trigger = name
            if name == 'position_trigger':
                data['rack_slot'] = observed.get('vision_rack_slot', 1)
            if name.startswith(('rack_working', 'boxing_trigger')):
                slot = 2 if name.endswith('_2') else 1
                field = 'rack_barcode_2' if slot == 2 else 'rack_barcode'
                data = {'rack_slot': slot, 'rack_barcode': str(sample.get(field) or '').strip(),
                        'rack_round': observed.get(field + '_round')}
                if name.startswith('rack_working'):
                    if simultaneous_work:
                        messages.append(('mes', '[报警] 两个料箱工作信号同时上升，无法唯一确定产品归属；本次不绑定，请复位后重新触发'))
                        continue
                    if not valid_barcode(product) or not valid_barcode(data['rack_barcode']):
                        messages.append(('mes', f'{name}：本次扫码产品码或对应料框码无效，等待有效扫码及工作信号重触发'))
                        continue
                    if not observed.get('product_pending', False):
                        messages.append(('mes', f'{name}：没有新的扫码完成上升沿或本次扫码已受理，跳过重复绑定：{product}'))
                        continue
                    data['product_barcode'] = product
                    data['product_scan_at'] = observed['product_scan_at']
                    data['product_scan_id'] = observed['product_scan_id']
                    # Consume at durable queue acceptance, not HTTP completion: a
                    # second edge must not enqueue the same pending/failed upload.
                    observed['product_pending'] = False
                    trigger = 'mark_trigger'
                else:
                    trigger = 'boxing_trigger'
            events.append({'trigger': trigger, 'source_signal': name, 'data': data,
                           'consumed': True, 'accepted_at': timezone.now().isoformat()})
            messages.append(('3d' if name == 'position_trigger' else
                             '2d' if name == 'foam_trigger' else 'mes',
                             f'{name} 0→1，锁定输入：{data}'))
    return events, messages
