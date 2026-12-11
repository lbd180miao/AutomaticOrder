"""Inspection log snapshots: local audit plus nonblocking remote audit cache."""
import json
import logging
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timezone as utc

from django.conf import settings
from django.db.models import Q
from django.shortcuts import render
from django.utils import timezone

from .models import PLCListenerLog
from .operator_logs import local_message, communication_message, ng_message, compact_repeated_errors

# Low-level INFO PLC point chatter and internal timing/wrapper rows are excluded
# from the default operator key-log view so real PLC/MES/vision/device/trigger
# events and all WARN/ERROR rows stay clearly visible without duplicates.
LOW_LEVEL_PLC_NOISE = (
    (
        Q(level='INFO', category='plc')
        & (
            Q(event_code__in=('plc.input_changed', 'plc.axis_written', 'plc.write_started'))
            | Q(event_code='plc.output_written', context__point='heartbeat')
            | Q(cause='PLC 输入发生变化')
            | Q(cause='业务流程要求更新输出', action__startswith='写入 layer_delta_')
        )
    )
    | Q(
        level='INFO',
        event_code__in=(
            'workflow.accepted',
            'workflow.completed',
            'vision.capture_timing',
            'vision.frame_save_timing',
            'vision.archive_timing',
            'vision.worker_exit',
            'mes.response_raw',
        ),
    )
    | Q(level='INFO', category='3d', event_code='legacy', message__contains='耗时：')
)

_lock = threading.Lock()
_remote = []
_refreshing = False
_checked = 0
_remote_error = ''


def _refresh_remote():
    global _remote, _refreshing, _checked, _remote_error
    from apps.mes.communication_views import gateway_call
    try:
        from apps.mes.remote_client import config
        from .remote_log_archive import sync
        events, more = sync(gateway_call, config()['gateway_url'].rstrip('/'))
        with _lock:
            _remote = []  # Persisted events are read from the archive, including after restart.
            _remote_error = '正在按顺序补拉外部电脑历史日志，下一轮继续。' if more else ''
    except Exception as exc:
        with _lock:
            _remote_error = '外部电脑事件同步失败，本机已存日志保留，恢复后按游标补拉；若返回 404，请更新外部电脑程序：' + str(exc)
    finally:
        with _lock:
            _checked = time.monotonic()
            _refreshing = False


def remote_events():
    global _refreshing
    with _lock:
        if not _refreshing and time.monotonic() - _checked >= 2:
            _refreshing = True
            threading.Thread(target=_refresh_remote, daemon=True, name='inspection-remote-log').start()
        return list(_remote), _remote_error


EVENT_LABELS = {
    'queued': 'AGV 已将请求落库，开始向外部电脑发送',
    'request_received': '外部电脑收到 AGV 请求及料框码，按配置准备查询 MES 或等待人工处理',
    'mes_request': '因收到业务请求，外部电脑开始访问 MES',
    'mes_response': '外部电脑收到 MES 返回信息',
    'http_return': '因请求状态已更新，外部电脑向 AGV 返回状态和结果',
    'gateway_response': 'AGV 收到外部电脑返回的状态和结果',
    'agv_response_received': '外部电脑已收到 AGV 回执：AGV 已收到响应值并保存',
    'transport_error': '因双机通信失败，请求保留并等待重试',
    'manual_reply': '因人工核对请求，外部电脑保存人工处理结果，等待 AGV 接收',
    'mode_changed': '因人工切换处理方式，后续新请求使用新模式',
}


def communication_entries(events):
    entries = []
    for event in events:
        try:
            data = event.get('data') or {}
            if isinstance(data, str):
                data = json.loads(data)
            if not isinstance(data, dict):
                raise ValueError('通信事件内容不是对象')
            outcome = data.get('result') if isinstance(data.get('result'), dict) else {}
            timestamp = datetime.fromtimestamp(float(event['created']), utc.utc)
            message = communication_message(event['kind'], data)
            level = data.get('level')
            if level not in ('INFO', 'WARN', 'ERROR'):
                level = ('WARN' if data.get('state') in ('unknown', 'waiting_manual') else 'ERROR'
                         if event['kind'] == 'transport_error' or data.get('state') == 'failed' or data.get('success') is False or outcome.get('success') is False else 'INFO')
            entries.append((timestamp, level, event.get('direction', '双机通信'), message,
                            str(data.get('trace_id') or event.get('task_id') or ''),
                            str(data.get('event_code') or 'mes.' + event['kind'])))
        except (ValueError, TypeError, KeyError):
            logging.getLogger(__name__).warning('跳过格式无效的通信事件')
    return entries


def log_context(request):
    from datetime import timedelta
    from urllib.parse import urlencode
    from django.utils.dateparse import parse_date
    from pathlib import Path
    from apps.mes.models import MesRecord

    raw_day = request.GET.get('log_date', '')
    day = parse_date(raw_day) if raw_day else timezone.localdate()
    if day is None:
        raise ValueError('日志日期或页码无效')
    try:
        page = int(request.GET.get('log_page', '1'))
    except (ValueError, TypeError) as exc:
        raise ValueError('日志日期或页码无效') from exc
    if not 1 <= page <= 10000:
        raise ValueError('日志日期或页码无效')
    start = timezone.make_aware(datetime.combine(day, datetime.min.time()))
    end = start + timedelta(days=1)
    query = request.GET.get('log_q', '').strip()[:200]
    category = request.GET.get('log_category', '')
    trace = request.GET.get('log_trace', '').strip()
    if trace and (len(trace) > 64 or not all(c.isalnum() or c in '-_' for c in trace)):
        raise ValueError('任务编号无效')
    if trace:
        category, query = '', ''  # A full process crosses dates and subsystem boundaries.
    order = '' if trace else '-'
    level_filter = request.GET.get('log_level', '')
    if level_filter not in ('', 'INFO', 'WARN', 'ERROR'):
        raise ValueError('级别无效')
    if trace:
        level_filter = ''
    names = {'2d': '2D 泡棉检测', '3d': '3D 料框定位', 'rack': 'AGV 料框码',
             'mes': 'MES 通信', 'connection': '设备连接', 'plc': 'PLC 读写'}
    limit = page * 100 + 1
    compact_default = not category and not trace and not query
    fetch_limit = max(limit * 6, 600) if compact_default else limit
    entries = []
    _, warning = remote_events()
    display_messages = {}
    if trace:
        rows = PLCListenerLog.objects.filter(trace_id=trace)
    elif not category:
        rows = PLCListenerLog.objects.filter(~LOW_LEVEL_PLC_NOISE, created_at__gte=start, created_at__lt=end)
    else:
        rows = PLCListenerLog.objects.filter(created_at__gte=start, created_at__lt=end)
    if level_filter:
        rows = rows.filter(level=level_filter)
    if category and category != 'all':
        rows = rows.filter(category=category)
    if query:
        rows = rows.filter(Q(message__icontains=query) | Q(cause__icontains=query) |
                           Q(outcome__icontains=query) | Q(context__icontains=query))
    for row in rows.order_by(order + 'created_at', order + 'pk')[:fetch_limit]:
        entry = (row.created_at, row.level, names.get(row.category, row.category), row.message, row.trace_id, row.event_code)
        entries.append(entry)
        display_messages[entry] = local_message(row)

    # Filter in each source before applying limits; historical dates are not
    # hidden by a newer day's messages. Full per-frame NG data is opt-in.
    pattern = '%' + query.replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
    import param_storage
    runtime_dir = param_storage.runtime_data_dir(settings.DATA_DIR)
    data_dir = Path(settings.DATA_DIR)
    if category == '2d-ng' and level_filter in ('', 'ERROR'):
        path = runtime_dir / 'foam_ng.sqlite3'
        if not path.is_file() and runtime_dir != data_dir:
            path = data_dir / 'foam_ng.sqlite3'
        if path.is_file():
            try:
                with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=.1)) as db:
                    for created, raw in db.execute(
                        "SELECT created,result FROM ng_results WHERE julianday(created)>=julianday(?) AND julianday(created)<julianday(?) AND result LIKE ? ESCAPE '!' ORDER BY created DESC LIMIT ?",
                        (start.isoformat(), end.isoformat(), pattern, limit)):
                        result = json.loads(raw)
                        entry = (datetime.fromisoformat(created), 'ERROR', '2D 不合格记录', raw, '', 'foam.ng_frame')
                        entries.append(entry)
                        display_messages[entry] = ng_message(result)
            except (sqlite3.Error, ValueError) as exc:
                warning += ' NG 历史暂时无法读取：' + str(exc)

    if category in ('', 'all', 'mes'):
        records = MesRecord.objects.filter(response_payload__trace_id=trace) if trace else MesRecord.objects.filter(created_at__gte=start, created_at__lt=end)
        pending_states = ('pending', 'accepted', 'running', 'waiting_manual', 'unknown')
        uncertain = (Q(response_payload__has_key='gateway_state') &
                     Q(response_payload__gateway_state__in=pending_states))
        if level_filter in ('INFO', 'ERROR'):
            records = records.filter(success=level_filter == 'INFO').exclude(uncertain)
        elif level_filter == 'WARN':
            records = records.filter(uncertain)
        if query:
            records = records.filter(Q(request_payload__icontains=query) | Q(response_payload__icontains=query) | Q(error_message__icontains=query))
        for row in records.order_by(order + 'created_at', order + 'pk')[:limit]:
            level = 'WARN' if (row.response_payload or {}).get('gateway_state') in pending_states else 'INFO' if row.success else 'ERROR'
            entry = (row.created_at, level, 'MES 业务结果', str(row.pk),
                str((row.response_payload or {}).get('trace_id', '')), 'mes.business_result')
            entries.append(entry)
            display_messages[entry] = communication_message('business_result', {'action': row.action, 'payload': row.request_payload, 'result': {**(row.response_payload or {}), 'success': row.success,
                    'error_message': row.error_message or (row.response_payload or {}).get('error_message', '')}})

    if category in ('', 'all', 'mes', 'communication'):
        events = []
        seen_paths = set()
        for filename in ('mes_outbox.sqlite3', 'gateway.sqlite3', 'remote_inspection_logs.sqlite3'):
            candidates = [runtime_dir / filename]
            if runtime_dir != data_dir:
                candidates.append(data_dir / filename)
            path = next((candidate for candidate in candidates if candidate.is_file()), None)
            if path is None:
                continue
            resolved_key = str(path.resolve())
            if resolved_key in seen_paths:
                continue
            seen_paths.add(resolved_key)
            try:
                with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=.1)) as db:
                    db.row_factory = sqlite3.Row
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name='communication_events'").fetchone():
                        if trace:
                            where, args = "(CASE WHEN json_valid(data) THEN json_extract(data,'$.trace_id') END = ? OR task_id=?)", [trace, trace]
                        else:
                            where, args = "created>=? AND created<? AND (data LIKE ? ESCAPE '!' OR task_id LIKE ? ESCAPE '!')", [start.timestamp(), end.timestamp(), pattern, pattern]
                        # Filter derived communication levels before limiting/paging.
                        if level_filter:
                            where += " AND (CASE WHEN json_valid(data) THEN COALESCE(json_extract(data,'$.level'), CASE WHEN json_extract(data,'$.state') IN ('unknown','waiting_manual') THEN 'WARN' WHEN kind='transport_error' OR json_extract(data,'$.state')='failed' OR json_extract(data,'$.success')=0 OR json_extract(data,'$.result.success')=0 THEN 'ERROR' ELSE 'INFO' END) ELSE 'INFO' END)=?"
                            args.append(level_filter)
                        direction = 'ASC' if trace else 'DESC'
                        events.extend(dict(row) for row in db.execute(
                            f'SELECT task_id,direction,kind,data,created FROM communication_events WHERE {where} ORDER BY created {direction},id {direction} LIMIT ?', args + [fetch_limit]))
            except sqlite3.Error:
                warning += ' 本机通信日志暂时忙，下一次刷新自动重试。'
        entries.extend(communication_entries(events))
    entries = sorted(set(entries), key=lambda entry: (entry[0], entry[2], entry[3]), reverse=not bool(trace))
    def link(number):
        return '?' + urlencode(dict(log_date=day.isoformat(), log_q=query, log_category=category, log_page=number, log_trace=trace, log_level=level_filter))
    today = timezone.localdate()
    rendered = [(*entry[:3], display_messages.get(entry, entry[3]), *entry[4:]) for entry in entries]
    if compact_default:
        rendered = compact_repeated_errors(rendered)
    page_entries = rendered[(page-1)*100:page*100]
    return {
        'entries': page_entries,
        'log_warning': warning,
        'log_trace': trace, 'log_level': level_filter, 'log_date': day.isoformat(), 'log_today': today.isoformat(),
        'log_q': query, 'log_category': category, 'log_page': page,
        'log_is_live': (not trace) and (day == today) and (page == 1),
        'log_previous': link(page-1) if page > 1 else '',
        'log_next': link(page+1) if len(rendered) > page*100 else '',
    }


def log_response(request):
    from django.http import HttpResponseBadRequest
    try:
        context = log_context(request)
    except ValueError as exc:
        return HttpResponseBadRequest(str(exc))
    response = render(request, 'devices/inspection_live_log.html', context)
    response['Cache-Control'] = 'no-store'
    return response
