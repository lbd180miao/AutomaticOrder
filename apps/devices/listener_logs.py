"""Diagnostic records only; never delete production/MES or recipe data."""
import logging
import json
import re
from django.utils import timezone
from .models import PLCListenerLog, PLCLogWindow

CATEGORIES = {'foam_trigger': '2d', 'position_trigger': '3d', 'position_trigger_2': '3d',
              'rack_trigger': 'rack', 'mark_trigger': 'mes', 'local_stage': 'mes',
              'boxing_trigger': 'mes'}


def cleanup():
    # Keep historical causes and outcomes. Reading/writing logs must not erase them.
    PLCLogWindow.objects.get_or_create(pk=1, defaults={'started_at': timezone.now()})


def record(category, message, *, level=None, event_code='legacy', trace_id=None,
           cause='', action='', outcome='', context=None):
    try:
        from .log_context import current_trace
        # Compatibility is limited to legacy writers. New events always pass level.
        if level is None:
            level = ('ERROR' if any(s in str(message) for s in ('[ERROR]', '[报警]', '断线'))
                     or re.search(r'(?:判定|检测|计算完成)[：: ]*NG\b', str(message))
                     else 'WARN' if str(message).startswith('[WARN]') else 'INFO')
        if level not in ('INFO', 'WARN', 'ERROR'):
            raise ValueError('无效日志级别')
        cleanup()
        return PLCListenerLog.objects.create(category=category, message=str(message)[:8000],
            level=level, event_code=event_code, trace_id=trace_id if trace_id is not None else current_trace(),
            cause=cause, action=action, outcome=outcome, context=context or {})
    except Exception:
        logging.getLogger(__name__).exception('保存 PLC 监听记录失败')


def event(category, cause, action, result, *, level='INFO', event_code=None, trace_id=None, **context):
    """One human-readable causal event; callers never log credentials or images."""
    slot = context.get("rack_slot")
    if slot in (1, 2) and (category == "3d" or (category == "plc" and "z_values" in context)):
        trigger_label = f"3D定位触发{slot}"
        if trigger_label not in str(cause):
            cause = f"{trigger_label}：{cause}"
    details = json.dumps(context, ensure_ascii=False, default=str) if context else ''
    return record(category, f'[{level}] 因 {cause}；执行：{action}；结果：{result}' +
           (f'；关联：{details}' if details else ''), level=level, event_code=event_code or category + '.operation',
           trace_id=trace_id, cause=str(cause), action=str(action), outcome=str(result),
           context=json.loads(details) if details else {})
