"""Operator-facing wording; original audit data stays unchanged in storage."""
import re
import json
import ast


def plain(text):
    text = str(text or '').split('；关联：', 1)[0]
    if text.strip() in ('OK', 'SUCCESS'):
        return '通过'
    text = re.sub(r'^\[(?:INFO|WARN|ERROR|报警)\]\s*', '', text)
    # Older messages embedded Python dictionaries; show only useful business facts.
    if '{' in text:
        start, end = text.find('{'), text.rfind('}')
        if end >= start:
            try:
                raw = text[start:end+1]
                try:
                    data = json.loads(raw)
                except ValueError:
                    data = ast.literal_eval(raw)
                details = []
                if isinstance(data, dict):
                    for key, label in (('rack_code', '料框码'), ('rack_barcode', '料框码'),
                                       ('product_code', '产品码'), ('product_barcode', '产品码'),
                                       ('bin_code', '区位号'), ('error', '原因'), ('error_message', '原因'),
                                       ('errorMessage', '原因'), ('reason', '原因')):
                        if isinstance(data.get(key), (str, int, float)):
                            details.append(f'{label}：{data[key]}')
                    if isinstance(data.get('success'), bool):
                        details.append('处理成功' if data['success'] else '未处理成功')
                text = text[:start] + '；'.join(details) + text[end+1:]
            except (ValueError, SyntaxError, TypeError):
                text = text[:start] + '详细信息已保存' + text[end+1:]
    prefix_match = re.match(r'^([^；\n]*[\u4e00-\u9fff][^；\n]*：[^；\n]*；)\s*', text)
    prefix = prefix_match.group(1) if prefix_match else ''
    body = text[prefix_match.end():] if prefix_match else text
    if 'No Hikrobot camera was found' in text:
        return (prefix if 'No Hikrobot camera was found' in body else '') + '未找到 2D 相机，请检查相机电源和网线。'
    if any(word in text for word in ('RemoteDisconnected', 'Connection aborted', 'Connection closed by peer')):
        keep = prefix if any(word in body for word in ('RemoteDisconnected', 'Connection aborted', 'Connection closed by peer')) else ''
        return keep + '连接被中断，请检查对方设备是否开机、网络是否正常。'
    if any(word in text.lower() for word in ('receive timeout', 'read timed out', 'connect timeout', 'connection timeout')):
        keep = prefix if any(word in body.lower() for word in ('receive timeout', 'read timed out', 'connect timeout', 'connection timeout')) else ''
        return keep + '设备没有及时响应，请检查网络和设备状态。'
    text = text.replace('；执行：', '；').replace('；结果：', '；')
    text = re.sub(r'^因\s+', '', text)
    for before, after in {
        '当前结果失效': '当前检测结果不可用', '暂停使用旧帧': '停止使用之前的图像',
        '相机断流': '相机没有传回图像', '下一帧': '下一张图像', '当前帧': '当前图像',
        '持久化': '保存', 'NG': '不合格', 'UNKNOWN': '暂时无法判断',
        'FALLEN': '倒伏', 'NORMAL': '正常', '回读一致': '读取核对一致',
        '原任务编号': '原来的任务', 'ROI': '检测区域',
        'PLC 上升沿或有效新条码': 'PLC 发来启动信号或读到新的有效条码',
        'PLC 定位上升沿任务已受理': '已收到 PLC 的定位请求',
        '锁定输入并加入任务队列': '记录本次数据，准备处理',
        '已受理，新任务编号已保存': '请求已接收并保存',
        'position_trigger_2': '料架2定位请求', 'position_trigger': '定位请求', 'mark_trigger': '产品绑定请求',
        'local_stage': '产品条码本地暂存',
        'boxing_trigger': '装箱完成请求', 'rack_trigger': '料框查询请求',
    }.items():
        text = text.replace(before, after)
    text = re.sub(r'(?:任务|配方)\s*#\d+', lambda m: m.group().replace('#', ''), text)
    if text and not re.search(r'[\u4e00-\u9fff]', text):
        return '设备或程序返回异常，请联系维护人员查看详细记录。'
    return text


def duration(seconds):
    seconds = max(0, round(float(seconds)))
    minutes, seconds = divmod(seconds, 60)
    return f'{minutes}分{seconds}秒' if minutes else f'{seconds}秒'


def _plc_value_text(value):
    if value in ('', None):
        return '空'
    if isinstance(value, bool):
        return '开(1)' if value else '关(0)'
    if isinstance(value, float):
        return f'{value:.3f}'
    return str(value)


def _plc_point_label(point_name, fallback=''):
    from .plc_db100 import get_points_by_name
    point = get_points_by_name().get(point_name) if point_name else None
    if point is not None:
        return f'{point.description}（{point.name}）'
    return point_name or fallback


def _plc_point_address(point_name, context):
    if isinstance(context, dict) and context.get('address'):
        return str(context['address'])
    from .plc_db100 import get_points_by_name, format_db_address
    point = get_points_by_name().get(point_name) if point_name else None
    if point is None:
        return ''
    db_number = context.get('db') if isinstance(context, dict) else None
    offset = context.get('offset', point.offset) if isinstance(context, dict) else point.offset
    bit = context.get('bit', point.bit) if isinstance(context, dict) else point.bit
    try:
        return format_db_address(point.data_type, offset, bit, db_number=db_number)
    except (TypeError, ValueError):
        return ''


def local_message(row):
    code = row.event_code or ''
    context = row.context if isinstance(row.context, dict) else {}
    cause, action, outcome = plain(row.cause), plain(row.action), plain(row.outcome)
    if code.startswith('foam.decision.') and not code.endswith('.ended'):
        message = ('未确认左右均有泡棉，本次判定不合格。' if row.level == 'ERROR' else
                   '暂时无法判断泡棉状态，正在等待清晰、稳定的图像。' if row.level == 'WARN' else
                   '本次泡棉检测正常。')
        if context.get('raw_state') == 'UNKNOWN' and context.get('effective_result') == 'OK':
            message = '本次泡棉结果按 OK 处理（原未确认）；自动检测完成后结果位写 True（1），实际写入见 PLC 日志。'
        try:
            data, _ = json.JSONDecoder().raw_decode(row.outcome.split('依据：', 1)[1])
            sides = data.get('sides', {})
            names = {'left': '左侧', 'right': '右侧', 'front': '前侧', 'back': '后侧'}
            fallen = [names.get(name, '检测区域') for name, info in sides.items() if info.get('state') == 'FALLEN']
            if fallen:
                message += '未通过区域：' + '、'.join(fallen) + '。'
            from .failure_reasons import failure_reason, diagnostic_text
            reason = failure_reason(data, '')
            if reason:
                message += '原因：' + diagnostic_text(reason)
        except (ValueError, IndexError, TypeError, AttributeError):
            pass
    elif code.startswith('foam.capture.') and 'No Hikrobot camera was found' in row.cause:
        message = '未找到 2D 相机，泡棉检测暂时无法进行。系统正在自动重连，请检查相机电源和网线。'
    elif code.startswith('foam.capture.') and row.level == 'ERROR' and not code.endswith('.ended'):
        message = f'2D 相机图像获取失败：{cause} 系统正在尝试重新连接。'
    elif code == 'device.status.changed':
        device_name = context.get('device_name') or cause or '设备'
        address = str(context.get('address') or '').strip()
        target = f'{device_name}（{address}）' if address else device_name
        state = context.get('state') or ''
        state_label = {
            'online': '设备在线',
            'offline': '设备离线',
            'simulated': '模拟模式',
            'disabled': '已禁用',
            'unconfigured': '未配置',
        }.get(state, state or '状态更新')
        detail = plain(context.get('detail') or '')
        if detail and detail != state_label:
            message = f'{target}：{state_label}。{detail}'
        else:
            message = f'{target}：{state_label}。'
    elif code == 'plc.state_changed':
        message = plain(row.message)
    elif code == 'mes.request_sent':
        message = '；'.join(part for part in (action, outcome) if part) or plain(row.message)
    elif code.startswith('plc.connection.') and row.level == 'INFO' and not code.endswith('.ended'):
        address = str(context.get('address') or '').strip()
        target = f'PLC（{address}）' if address else 'PLC'
        message = f'{target}：设备在线，扫描正常，监听运行中。'
    elif code.startswith('plc.connection.') and row.level == 'ERROR' and not code.endswith('.ended'):
        if any(token in row.cause for token in ('S7 STRING', '数据不足', '地址冲突', '不支持的数据类型')):
            message = f'PLC 数据格式异常：{cause} 系统会自动重试。'
        else:
            message = f'PLC 暂时连接不上：{cause} 系统会自动重试。'
    elif code == 'plc.input_changed' or (row.cause == 'PLC 输入发生变化' and 'value' in context):
        label = _plc_point_label(context.get('point'), action)
        message = f'PLC 输入变化：{label} = {_plc_value_text(context.get("value"))}'
        addr = _plc_point_address(context.get('point'), context)
        if addr:
            message += f' [{addr}]'
    elif code in ('plc.output_written', 'plc.axis_written', 'plc.write_failed') or (
            row.cause == '业务流程要求更新输出' and 'value' in context):
        label = _plc_point_label(context.get('point'), action)
        addr = _plc_point_address(context.get('point'), context)
        suffix = f' [{addr}]' if addr else ''
        if row.level == 'ERROR':
            message = f'PLC 写入失败：{label} = {_plc_value_text(context.get("value"))}{suffix}；{outcome}'
        else:
            message = f'PLC 写入：{label} = {_plc_value_text(context.get("value"))}{suffix}'
    elif code in ('plc.write_verified', 'plc.batch_write_failed'):
        message = outcome or '补偿值已写入 PLC，并已读取核对。'
        if code == 'plc.batch_write_failed':
            message = f'PLC 回写未确认成功：{cause}；{message}'
        if context.get('address_range'):
            message += f" [{context['address_range']}]"
        if context.get('fallback_used'):
            message += '；使用配方备用 Z 计算'
        z_values = context.get('z_values')
        values = context.get('values')
        parts = []
        if isinstance(z_values, dict) and z_values:
            slot = context.get('rack_slot')
            if slot not in (1, 2):
                slot = 2 if any(k.startswith('layer_delta_z2_') for k in z_values) else 1
            z_items = [
                f'Z_{slot}[{idx}]={float(z_values[f"layer_delta_z{slot}_{idx}"]):+.9g}'
                for idx in range(5)
                if isinstance(z_values.get(f'layer_delta_z{slot}_{idx}'), (int, float))
            ]
            if z_items:
                parts.append('PLC ' + ', '.join(z_items) + ' mm')
        if isinstance(values, dict) and all(isinstance(values.get(a), (int, float)) for a in ('x', 'y', 'z')):
            summary = f'组1 X {values["x"]:+.2f}, Y {values["y"]:+.2f}, Z {values["z"]:+.2f}'
            if all(isinstance(values.get(a), (int, float)) for a in ('x2', 'y2', 'z2')):
                summary += f'；组2 X {values["x2"]:+.2f}, Y {values["y2"]:+.2f}, Z {values["z2"]:+.2f}'
            if all(isinstance(values.get(a), (int, float)) for a in ('x3', 'y3', 'z3')):
                summary += f'；组3 X {values["x3"]:+.2f}, Y {values["y3"]:+.2f}, Z {values["z3"]:+.2f}'
            if all(isinstance(values.get(a), (int, float)) for a in ('x4', 'y4', 'z4')):
                summary += f'；组4 X {values["x4"]:+.2f}, Y {values["y4"]:+.2f}, Z {values["z4"]:+.2f}'
            parts.append(f'本机 {summary} mm' if parts else f'{summary} mm')
        if parts:
            message = f'{message}（{"；".join(parts)}）'
    elif code == 'plc.write_retry':
        message = f'写入 PLC 后核对未通过：{cause} 系统会重试写入，不会重复拍照。'
    elif code == 'vision.result':
        message = '；'.join(part for part in (cause, action, outcome) if part)
        if context.get('fallback_used'):
            message += f"；备用机器人 Z：{context.get('fallback_source', {}).get('robot_z', [])}"
        if context.get('z_compensations') is not None:
            message += f"；计算偏差：{context['z_compensations']}（实际写入值见 PLC 回读日志）"
    elif row.cause or row.action or row.outcome:
        message = '；'.join(part for part in (cause, action, outcome) if part)
    else:
        message = plain(row.message)
    from .failure_reasons import failure_reason, diagnostic_text
    reason = failure_reason(context, '')
    if reason:
        detail = diagnostic_text(reason)
        if detail not in message:
            message += '；原因：' + detail
    if row.level == 'ERROR':
        for raw in (row.cause, row.outcome):
            if raw and plain(raw) == '设备或程序返回异常，请联系维护人员查看详细记录。':
                detail = diagnostic_text(raw)
                if detail not in message:
                    message += '；' + detail
        facts = []
        for key, label in (('task_id', '任务'), ('recipe_id', '配方'), ('rack_slot', '料架'),
                           ('error_code', '错误码'), ('http_status', 'HTTP状态'),
                           ('expected', '期望值'), ('actual', '实际值')):
            value = context.get(key)
            if value is not None and isinstance(value, (str, int, float)):
                facts.append(f'{label}：{value}')
        if facts:
            message += '；' + '，'.join(facts)
    if code.endswith('.summary'):
        count = context.get('count')
        elapsed = context.get('duration_seconds')
        unit = '张图像' if code.startswith('foam.decision.') else '次'
        if isinstance(count, (int, float)) and isinstance(elapsed, (int, float)):
            verb = '检测' if code.startswith('foam.decision.') else '尝试'
            message += f' 已持续{duration(elapsed)}，累计{verb}{count:g}{unit}。'
    return message


ACTIONS = {'GET_RACK_RECIPE': '查询料框类型', 'UPLOAD_PRODUCT_BARCODE': '绑定产品条码',
           'UPLOAD_BOXING_RESULT': '上传装箱结果', 'SELF_TEST': '检查双机通信'}


def compact_repeated_errors(entries):
    """Summarize page-local diagnostic records, not inferred outage episodes.

    Keep the newest wording (including cumulative retry counts). Never add
    cumulative counts together or merge business results and recovery records.
    """
    result, groups = [], {}
    for entry in entries:
        stamp, level, source, message, trace, code = entry
        family = code.rsplit('.', 1)[0]
        is_connection_error = source == '设备连接' and code in ('legacy', 'device.status.changed')
        eligible = level == 'ERROR' and (
            code in ('plc.heartbeat_failed', 'mes.transport_error')
            or is_connection_error
            or (family in ('plc.connection', 'foam.plc', 'foam.capture')
                and code.endswith(('.changed', '.summary')))
        )
        if not eligible:
            result.append(entry)
            continue
        if code == 'plc.heartbeat_failed':
            key = (source, code, trace, message)
        elif code == 'mes.transport_error' or is_connection_error:
            key = (source, code, trace, message)
        else:
            key = (source, family, trace)
        if key not in groups:
            groups[key] = [len(result), 1, stamp, stamp]
            result.append(entry)
        else:
            group = groups[key]
            group[1] += 1
            group[2] = min(group[2], stamp)
            group[3] = max(group[3], stamp)
    from django.utils import timezone
    for index, count, first, last in groups.values():
        if count < 2:
            continue
        entry = result[index]
        start = timezone.localtime(first).strftime('%H:%M:%S')
        end = timezone.localtime(last).strftime('%H:%M:%S')
        message = entry[3] + f' 【本页同类异常合并 {count} 条，{start}—{end}】'
        result[index] = (*entry[:3], message, *entry[4:])
    return result


def communication_message(kind, data):
    payload = data.get('payload') if isinstance(data.get('payload'), dict) else {}
    result = data.get('result') if isinstance(data.get('result'), dict) else data
    labels = {
        'queued': '请求已保存，正在发给外部电脑。',
        'request_received': '外部电脑已收到请求。',
        'mes_request': '外部电脑正在向 MES 发送请求。',
        'mes_response': '外部电脑收到 MES 返回信息。',
        'http_return': '外部电脑已返回处理结果。',
        'gateway_response': '本机已收到外部电脑的处理结果。',
        'agv_response_received': '外部电脑已收到 AGV 回执：AGV 已收到响应值并保存。',
        'transport_error': '暂时联系不上外部电脑，请求已保留，系统会自动重试。请检查外部电脑是否开机及网络是否正常。',
        'manual_reply': '工作人员已填写处理结果。',
        'mode_changed': '已切换处理方式。',
        'business_result': 'MES 业务处理结果。',
    }
    parts = [labels.get(kind, '通信状态已更新。')]
    if kind == 'agv_response_received' and data.get('received_at'):
        from datetime import datetime, timezone as utc
        from django.utils import timezone
        received = timezone.localtime(datetime.fromtimestamp(data['received_at'], utc.utc))
        parts.append('AGV 接收时间：' + received.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3] + '。')
    action = data.get('action')
    if action in ACTIONS:
        parts.append(ACTIONS[action] + '。')
    state = data.get('state') or result.get('gateway_state')
    if state in ('unknown', 'waiting_manual', 'pending', 'accepted', 'running'):
        parts.append({'unknown': '结果尚未确认，请先人工核对，避免重复提交。',
                      'waiting_manual': '等待工作人员处理。', 'pending': '等待发送。',
                      'accepted': '对方已接收，等待处理。', 'running': '正在处理中。'}[state])
    elif result.get('success') is True or state == 'succeeded':
        parts.append('处理成功。')
    elif result.get('success') is False or state == 'failed':
        from .failure_reasons import failure_reason, diagnostic_text
        parts.append('处理失败：' + diagnostic_text(failure_reason(result)))
    if kind == 'transport_error':
        from .failure_reasons import failure_reason, diagnostic_text
        parts.append('原因：' + diagnostic_text(failure_reason(data)))
    for key, label in (('rack_code', '料框码'), ('product_code', '产品码'), ('pkg_type_code', '料框类型'), ('bin_code', '区位号')):
        value = result.get(key) or payload.get(key)
        if value is not None and isinstance(value, (str, int, float)):
            parts.append(f'{label}：{value}。')
    if kind == 'mode_changed':
        parts.append('新请求由工作人员处理。' if data.get('mode') == 'manual' else '新请求由系统自动处理。')
    return ' '.join(parts)


def ng_message(result):
    names = {'left': '左侧', 'right': '右侧', 'front': '前侧', 'back': '后侧'}
    sides = [names.get(name, name) for name, value in result.get('sides', {}).items() if value.get('state') == 'FALLEN']
    from .failure_reasons import failure_reason, diagnostic_text
    reason = failure_reason(result, '')
    message = ('、'.join(sides) + '检测到倒伏' if sides else '泡棉检测不合格')
    if reason:
        message += '；原因：' + diagnostic_text(reason)
    return message + '。检测图像的详细依据已保存。'
