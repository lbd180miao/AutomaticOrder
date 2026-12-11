"""Snapshot-based routing for two alternating racks; input bits are PLC-owned."""
from django.utils import timezone
from uuid import uuid4

from apps.core.barcode_validator import is_rack_reset_keyword, validate_rack_barcode

EDGE_TRIGGERS = ('scan_complete', 'boxing_trigger', 'boxing_trigger_2')
POSITION_TRIGGERS = ('position_trigger', 'position_trigger_2')
STATE_BITS = ('rack_working', 'rack_working_2')
TRIGGERS = EDGE_TRIGGERS + POSITION_TRIGGERS + STATE_BITS


def valid_barcode(value):
    text = str(value or '').strip()
    return bool(text) and text.casefold() != 'noread'


def valid_rack_barcode(value):
    return not is_rack_reset_keyword(value)


def collect_events(observed, samples, *, initialize=False, scan_address=None):
    from apps.devices.plc_db100 import format_db_address, get_active_profile
    profile = get_active_profile()
    if scan_address is None:
        scan_pt = profile.points_by_name['scan_complete']
        scan_address = f'{scan_pt.offset}.{scan_pt.bit}'
    events, messages = [], []
    if 'scan_complete' not in observed:
        # A pending value from the old string-change contract is not a scan event.
        observed['product_pending'] = False
        observed.pop('product_scan_at', None)
        observed.pop('product_scan_id', None)
    if initialize:
        for slot, key in ((1, 'rack_working'), (2, 'rack_working_2')):
            if not samples[0].get(key):
                observed.pop(f'waiting_rack_products_{slot}', None)
                observed.pop(f'local_stage_slot_round_{slot}', None)
        for name in EDGE_TRIGGERS + STATE_BITS:
            observed[name] = bool(samples[0].get(name))
        for name in POSITION_TRIGGERS:
            observed.setdefault(name, False)
    for sample in samples:
        now = timezone.now().isoformat()
        # Deferred scans belong to their original working slot. A falling work
        # signal ends that ownership; never bind them to the next rack's load.
        for slot, key in ((1, 'rack_working'), (2, 'rack_working_2')):
            if observed.get(key) and sample.get(key) is False:
                observed.pop(f'waiting_rack_products_{slot}', None)
                observed.pop(f'local_stage_slot_round_{slot}', None)
        working = [slot for slot, key in ((1, 'rack_working'), (2, 'rack_working_2')) if sample.get(key)]
        if working:
            observed['vision_rack_slot'] = working[0] if len(working) == 1 else 0
        else:
            # Both rack_working and rack_working_2 are False: close the active
            # rack-less local staging round so the next active round creates fresh rows.
            observed.pop('local_stage_round', None)

        for slot, field in ((1, 'rack_barcode'), (2, 'rack_barcode_2')):
            raw = sample.get(field)
            if raw is None:
                continue
            code = str(raw).strip()
            if is_rack_reset_keyword(code):
                if observed.get(field):
                    observed[field] = ''
                    messages.append((
                        'rack',
                        f'AGV 从 PLC 读到料框{slot}重置关键字：{code or "空"}；已重置料框{slot}码，等待下次扫码，不查询 MES',
                    ))
                continue
            waiting = observed.get(f'waiting_rack_products_{slot}', []) if slot in working else []
            ready = waiting and validate_rack_barcode(code).is_valid
            if code != observed.get(field) or ready:
                observed[field] = code
                # Adopt the local staging round, preserving its stored products.
                observed[field + '_round'] = (waiting[0]['rack_round'] if ready
                                             else f'{now}:{uuid4().hex[:8]}:{slot}')
                observed[f'process_round_{slot}'] = observed[field + '_round']
                observed[f'process_code_{slot}'] = code
                events.append({'trigger': 'rack_trigger', 'consumed': True,
                                   'accepted_at': now,
                                   'data': {'rack_barcode': code, 'rack_slot': slot,
                                            'rack_round': observed[field + '_round']}})
                messages.append(('rack', f'AGV 从 PLC 读到料框{slot}码：{code or "空"}；有效新码进入 MES 查询队列'))
                if ready:
                    for staged in waiting:
                        data = {**staged, 'rack_barcode': code,
                                'rack_round': observed[field + '_round']}
                        events.append({'trigger': 'mark_trigger', 'consumed': True,
                                       'accepted_at': now, 'data': data,
                                       'source_signal': 'rack_barcode_ready'})
                    observed.pop(f'waiting_rack_products_{slot}', None)
                    observed.pop(f'local_stage_slot_round_{slot}', None)
                    messages.append(('mes', f'料框{slot}码已到达：{code}；补交本轮先到的 {len(waiting)} 个产品条码'))

        scan_rising = bool(sample.get('scan_complete')) and observed.get('scan_complete') is False
        working_became_true = [
            (slot, key)
            for slot, key in ((1, 'rack_working'), (2, 'rack_working_2'))
            if sample.get(key) and observed.get(key) is False
        ]
        observed['scan_complete'] = bool(sample.get('scan_complete'))
        observed['rack_working'] = bool(sample.get('rack_working'))
        observed['rack_working_2'] = bool(sample.get('rack_working_2'))

        if scan_rising:
            product = str(sample.get('product_barcode') or '').strip()
            observed['product_barcode'] = product
            observed['product_scan_at'] = now
            observed['product_scan_id'] = uuid4().hex
            observed['product_pending'] = valid_barcode(product)
            if not valid_barcode(product):
                scan_hint = '；无效条码，等待重新扫码'
            elif len(working) == 1:
                slot = working[0]
                field = 'rack_barcode_2' if slot == 2 else 'rack_barcode'
                live_rack = str(sample.get(field) or '').strip()
                if valid_rack_barcode(live_rack) and validate_rack_barcode(live_rack).is_valid:
                    scan_hint = f'；当前料箱 {slot} 工作中（true），立即执行料箱 {slot} 绑定'
                else:
                    scan_hint = f'；当前料箱 {slot} 工作中（true）且无有效料框码，本机暂存到料框 {slot} 当前轮次'
            elif len(working) == 2:
                scan_hint = '；检测到两路料箱工作状态均为 true，核对归属'
            else:
                scan_hint = '；当前无料箱处于工作中（true），等待料箱 1/2 工作中置 true'
            messages.append(('mes', f'扫码完成 {scan_address} 0→1，读取本次产品条码：{product or "空"}{scan_hint}'))
            reason = ('扫码结果为空或 NoRead，请重新扫码' if not valid_barcode(product)
                      else '两个料箱工作信号同时为 true，无法唯一确定产品归属' if len(working) == 2
                      else '等待确定工作料框，尚未提交 MES 绑定')
            observed.setdefault('unassigned_products', []).append({
                'code': product or '（空条码）', 'bound': False, 'reason': reason,
                'scan_id': observed['product_scan_id'],
            })
            if not valid_barcode(product) or not working:
                messages.append(('mes', f'[报警] 产品条码 {product or "（空条码）"} 未绑定：{reason}'))

        product = observed.get('product_barcode', '')

        def _remember_process_product(slot, round_id):
            key = f'process_products_{slot}'
            current = observed.get(key, {})
            codes = list(current.get('codes', [])) if current.get('round') == round_id else []
            if product not in codes:
                codes.append(product)
            observed[key] = {'round': round_id, 'codes': codes}
            observed['unassigned_products'] = [
                item for item in observed.get('unassigned_products', [])
                if item.get('scan_id') != observed.get('product_scan_id')
            ]

        def _enqueue_product_binding(slot, source_signal, trigger_desc):
            if not valid_barcode(product):
                messages.append(('mes', f'{source_signal}：本次扫码产品码无效，等待有效条码后重新扫码'))
                return False
            field = 'rack_barcode_2' if slot == 2 else 'rack_barcode'
            live_rack = str(sample.get(field) or '').strip()
            has_valid_rack = valid_rack_barcode(live_rack) and validate_rack_barcode(live_rack).is_valid
            if has_valid_rack:
                observed[f'process_round_{slot}'] = observed.get(field + '_round', '')
                observed[f'process_code_{slot}'] = live_rack
                data = {
                    'rack_slot': slot,
                    'rack_barcode': live_rack,
                    'rack_round': observed.get(field + '_round'),
                    'product_barcode': product,
                    'product_scan_at': observed['product_scan_at'],
                    'product_scan_id': observed['product_scan_id'],
                }
                # Consume at durable queue acceptance, not HTTP completion: a
                # subsequent poll must not enqueue the same pending/failed upload.
                observed['product_pending'] = False
                _remember_process_product(slot, data['rack_round'])
                events.append({'trigger': 'mark_trigger', 'source_signal': source_signal, 'data': data,
                               'consumed': True, 'accepted_at': timezone.now().isoformat()})
                if not scan_rising:
                    messages.append(('mes', f'{trigger_desc}；料框 {slot} 码：{live_rack}；产品码：{product}，加入 MES 绑定队列'))
                return True

            # No valid rack barcode: never reuse a cached rack barcode or call MES,
            # but still consume and locally stage the product into this slot's round.
            local_round_prefix = observed.get('local_stage_round')
            if not local_round_prefix:
                local_round_prefix = f'local:{now}:{uuid4().hex[:8]}'
                observed['local_stage_round'] = local_round_prefix
            stage_round = observed.setdefault(f'local_stage_slot_round_{slot}',
                                              f'{local_round_prefix}:{uuid4().hex[:8]}:{slot}')
            data = {
                'rack_slot': slot,
                'rack_barcode': '',
                'rack_round': stage_round,
                'product_barcode': product,
                'product_scan_at': observed['product_scan_at'],
                'product_scan_id': observed['product_scan_id'],
            }
            observed[f'process_round_{slot}'] = data['rack_round']
            observed[f'process_code_{slot}'] = ''
            observed['product_pending'] = False
            _remember_process_product(slot, data['rack_round'])
            observed.setdefault(f'waiting_rack_products_{slot}', []).append(dict(data))
            messages.append(('mes', f'[报警] 产品条码 {product} 未绑定：无有效料框 {slot} 码，仅本机暂存，不上传 MES'))
            events.append({'trigger': 'local_stage', 'source_signal': source_signal, 'data': data,
                           'consumed': True, 'accepted_at': timezone.now().isoformat()})
            if not scan_rising:
                messages.append(('mes', f'{trigger_desc}（无有效料框 {slot} 码，产品码 {product} 本机暂存，不上传 MES）'))
            return True

        # rack_working / rack_working_2 are level state bits: whenever a rack is
        # True it owns the station steps. Bind a pending scan as soon as a unique
        # working rack is active (whether it stayed True or just became True).
        if observed.get('product_pending', False) and (scan_rising or working_became_true):
            if len(working) == 1:
                slot = working[0]
                sig = 'rack_working_2' if slot == 2 else 'rack_working'
                desc = (f'扫码完成 {scan_address} 0→1（料箱 {slot} 工作中）'
                        if scan_rising else f'料箱 {slot} 工作中（true）受理待绑定扫码')
                _enqueue_product_binding(slot, sig, desc)
            elif len(working) == 2:
                if len(working_became_true) == 1:
                    slot, sig = working_became_true[0]
                    _enqueue_product_binding(slot, sig, f'料箱 {slot} 工作中（true）受理本次扫码')
                elif len(working_became_true) == 2:
                    messages.append(('mes', '[报警] 两个料箱工作信号同时上升，无法唯一确定产品归属；本次不绑定，请复位后重新触发'))
                else:
                    messages.append(('mes', '[报警] 两个料箱工作信号同时为高，无法唯一确定产品归属；本次不绑定，请仅保持一个料箱为 true'))

        for slot, name in (
            (1, 'position_trigger'),
            (2, 'position_trigger_2'),
        ):
            value = bool(sample.get(name))
            triggered = value and not observed.get(name)
            observed[name] = value
            if not triggered:
                continue
            pt = profile.points_by_name[name]
            full_addr = format_db_address(pt.data_type, pt.offset, pt.bit, db_number=profile.db_number)
            received_at = timezone.localtime()
            received_text = received_at.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]
            data = {
                'rack_slot': slot,
                'trigger_name': f'3D定位触发{slot}',
                'trigger_address': full_addr,
                'received_at': received_at.isoformat(),
            }
            events.append({
                'trigger': 'position_trigger',
                'source_signal': name,
                'data': data,
                'consumed': True,
                'accepted_at': received_at.isoformat(),
            })
            messages.append((
                '3d',
                f'{received_text} 收到3D定位触发{slot}（{full_addr}=True），料架{slot}进行3D拍照',
            ))

        for name in ('boxing_trigger', 'boxing_trigger_2'):
            value = bool(sample.get(name))
            rising = value and observed.get(name) is False
            observed[name] = value
            if not rising:
                continue
            slot = 2 if name.endswith('_2') else 1
            field = 'rack_barcode_2' if slot == 2 else 'rack_barcode'
            rack_code = str(sample.get(field) or '').strip()
            pt = profile.points_by_name[name]
            box_addr = format_db_address(pt.data_type, pt.offset, pt.bit, db_number=profile.db_number)
            data = {'rack_slot': slot, 'rack_barcode': rack_code,
                    'rack_round': observed.get(field + '_round')}
            events.append({'trigger': 'boxing_trigger', 'source_signal': name, 'data': data,
                           'consumed': True, 'accepted_at': timezone.now().isoformat()})
            messages.append(('mes', f'PLC 触发：MES 封箱上传触发 {slot}（{box_addr}） 0→1；料框码：{rack_code or "空"}'))
    return events, messages
