"""Extract diagnostic fields without dumping requests, credentials or images."""

REASON_KEYS = ('error_message', 'errorMessage', 'error', 'reason', 'failure_reason',
               'failure_reasons', 'quality_reasons', 'quality_failures', 'plc_block_reason')


def failure_reason(data, fallback='未返回具体原因，请检查上游接口或算法输出'):
    reasons = []

    def add(value):
        if isinstance(value, str) and value.strip() and value.strip() not in reasons:
            reasons.append(value.strip())
        elif isinstance(value, (list, tuple)):
            for item in value:
                add(item)

    def visit(value, depth=0):
        if not isinstance(value, dict) or depth > 4:
            return
        for key in REASON_KEYS:
            add(value.get(key))
        if not reasons:
            add(value.get('message'))
        for key in ('result', 'registration', 'product_registration', 'robot_result', 'response', 'mes_data'):
            visit(value.get(key), depth+1)
        for point in value.get('points', []) if isinstance(value.get('points'), list) else []:
            if isinstance(point, dict) and point.get('success') is False:
                detail = failure_reason({k: point[k] for k in REASON_KEYS if k in point}, '') or point.get('status')
                if detail:
                    add(f"{point.get('name', '铆钉')}：{detail}")
        sides = value.get('sides')
        if isinstance(sides, dict):
            for name, side in sides.items():
                if isinstance(side, dict):
                    detail = failure_reason(side, '')
                    if detail:
                        label = {'left': '左侧', 'right': '右侧', 'front': '前侧', 'back': '后侧'}.get(name, name)
                        add(f'{label}：{detail}')

    if isinstance(data, str):
        add(data)
    else:
        visit(data)
    return '；'.join(reasons) or fallback


def diagnostic_text(value):
    from .operator_logs import plain
    text = str(value or '')
    rendered = plain(text)
    if rendered == '设备或程序返回异常，请联系维护人员查看详细记录。':
        return '返回原因：' + text
    return rendered
