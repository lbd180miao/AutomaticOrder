"""MES 服务层：封装 MES 调用，记录每次请求/响应，支持失败重传。"""
from apps.devices.log_context import traced
import json
import logging
from urllib.parse import urlsplit

from django.conf import settings
from django.db.models import Count, Q
from django.utils import timezone

from apps.core.constants import MesAction
from .client import HttpMesClient, SimulatedMesClient, UnconfiguredMesClient
from .models import MesRecord, PkgTypeMapping

logger = logging.getLogger(__name__)


def map_pkg_type(response):
    """保留 MES 原始数据，通过配置表解释编码；旧 REST 无此字段时保持兼容。"""
    if not response.get('success'):
        return response
    inner = response.get('mes_data') or {}
    if 'pkg_type_code' not in response and 'PkgTypeCode' not in response and 'PkgTypeCode' not in inner:
        return response
    raw = response.get('pkg_type_code', response.get('PkgTypeCode', inner.get('PkgTypeCode')))
    code = str(raw).strip() if raw is not None else ''
    result = {**response, 'pkg_type_code': code}
    mapping = PkgTypeMapping.objects.filter(pkg_type_code=code).first() if code else None
    if mapping is None or not mapping.enabled:
        result.update(success=False, business=True,
                      error=f'PkgTypeCode={code or "空"} 未配置有效映射，请维护料框类型写进 PLC 映射库')
    else:
        result['rack_type'] = mapping.rack_type
    return result


def resolve_plc_rack_type(response):
    """Resolve against local configuration at the PLC boundary, including gateway responses."""
    inner = response.get('mes_data') or {}
    has_code = any(key in response for key in ('pkg_type_code', 'PkgTypeCode')) or 'PkgTypeCode' in inner
    mapping = None
    if has_code:
        raw = response.get('pkg_type_code', response.get('PkgTypeCode', inner.get('PkgTypeCode')))
        code = str(raw).strip() if raw is not None else ''
        mapping = PkgTypeMapping.objects.filter(pkg_type_code=code, enabled=True).first() if code else None
    else:
        # Older REST/simulated responses have only the rack type label (e.g. 两层/三层/四层/4层/五层).
        rack_label = str(response.get('rack_type') or (response.get('recipe') or {}).get('rack_type') or '').strip()
        from .rack_types import layer_count
        layers = layer_count(rack_label)
        code = f'{layers}LayerRack' if layers else ''
        if code:
            mapping = PkgTypeMapping.objects.filter(pkg_type_code=code, enabled=True).first()
        if mapping is None and rack_label:
            mapping = PkgTypeMapping.objects.filter(rack_type=rack_label, enabled=True).first()
    if mapping is None or mapping.plc_value is None:
        raise ValueError(f'PkgTypeCode={code or "空"} 未配置有效 PLC 写入值，请维护料框类型写进 PLC 映射库')
    return mapping.plc_value


def valid_mes_url(value):
    if not isinstance(value, str) or any(c.isspace() for c in value):
        return False
    try:
        parsed = urlsplit(value)
        return parsed.scheme in {'http', 'https'} and bool(parsed.hostname) and (
            parsed.port is None or 1 <= parsed.port <= 65535)
    except ValueError:
        return False


def get_mes_client():
    """按配置返回 MES 客户端实例。

    MES_PROTOCOL:
      - 'rest'（默认）：内部 REST 风格 HttpMesClient；
      - 'soap'：延锋 YFPO WCF(SOAP) 客户端（20260801 校验 / 20260802 绑定 / 20260803 封箱）。
    仅显式模拟开关允许模拟成功；真实模式地址无效时返回配置失败。
    """
    if getattr(settings, 'MES_GATEWAY_ENABLED', False):
        from .remote_client import RemoteMesClient
        return RemoteMesClient()
    conf = getattr(settings, 'AUTOMATIC_ORDER', {})
    base_url = conf.get('MES_BASE_URL') or ''
    if conf.get('USE_SIMULATED_DEVICES', False):
        return SimulatedMesClient()
    if not valid_mes_url(base_url):
        return UnconfiguredMesClient()
    timeout = conf.get('MES_TIMEOUT', conf.get('DEVICE_TIMEOUT_SECONDS', 20))
    protocol = (conf.get('MES_PROTOCOL') or 'rest').strip().lower()
    if protocol == 'soap':
        from .yfpo_soap_client import YfpoSoapMesClient
        custom_headers = conf.get('MES_CUSTOM_HEADERS', {})
        if isinstance(custom_headers, str):
            try:
                custom_headers = json.loads(custom_headers or '{}')
            except (TypeError, ValueError):
                raise ValueError('MES_CUSTOM_HEADERS 必须是合法的 JSON 对象') from None
        if not isinstance(custom_headers, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in custom_headers.items()
        ):
            raise ValueError('MES_CUSTOM_HEADERS 必须是字符串键值对对象')
        return YfpoSoapMesClient(
            base_url=base_url,
            factory_code=conf.get('MES_FACTORY_CODE', ''),
            prod_line_code=conf.get('MES_PROD_LINE_CODE', ''),
            timeout=timeout,
            soap_action='http://tempuri.org/IBaseService/InvokeMethod',
            content_type=conf.get('MES_CONTENT_TYPE', 'text/xml; charset=utf-8'),
            authorization=conf.get('MES_AUTHORIZATION', ''),
            custom_headers=custom_headers,
        )
    token = conf.get('MES_TOKEN') or None
    return HttpMesClient(base_url=base_url, timeout=timeout, token=token)


def describe_mes_runtime():
    """返回当前生效的 MES 运行配置（供前端只读展示，不含敏感 token）。"""
    if getattr(settings, 'MES_GATEWAY_ENABLED', False):
        from .remote_client import config
        return {'mode': 'gateway', 'protocol': 'http-gateway', 'base_url': config()['gateway_url'],
                'factory_code': '', 'prod_line_code': '', 'timeout': config().get('wait_seconds', 45),
                'use_simulated': False, 'has_authorization': True}
    conf = getattr(settings, 'AUTOMATIC_ORDER', {})
    base_url = conf.get('MES_BASE_URL') or ''
    use_sim = bool(conf.get('USE_SIMULATED_DEVICES', False))
    protocol = (conf.get('MES_PROTOCOL') or 'rest').strip().lower()
    if use_sim:
        mode = 'simulated'
    elif not valid_mes_url(base_url):
        mode = 'unconfigured'
    else:
        mode = protocol
    return {
        'mode': mode,
        'protocol': protocol,
        'base_url': base_url,
        'factory_code': conf.get('MES_FACTORY_CODE', ''),
        'prod_line_code': conf.get('MES_PROD_LINE_CODE', ''),
        'soap_action': 'http://tempuri.org/IBaseService/InvokeMethod',
        'content_type': conf.get('MES_CONTENT_TYPE', 'text/xml; charset=utf-8'),
        'has_authorization': bool(conf.get('MES_AUTHORIZATION', '')),
        'timeout': conf.get('MES_TIMEOUT', conf.get('DEVICE_TIMEOUT_SECONDS', 20)),
        'use_simulated': use_sim,
    }


class MesService:
    """封装 MES 调用并持久化每次请求/响应记录。"""

    def __init__(self, client=None):
        self.client = client or get_mes_client()

    def _record(self, action, request_payload, response, product=None, rack=None):
        from apps.devices.log_context import current_trace
        if current_trace() and not response.get('trace_id'):
            response = {**response, 'trace_id': current_trace()}
        success = bool(response.get('success'))
        error_msg = ''
        if not success:
            from apps.devices.failure_reasons import failure_reason
            error_msg = failure_reason(response, 'MES 返回失败但未提供具体原因')
        MesRecord.objects.create(
            action=action,
            product=product,
            rack=rack,
            request_payload=request_payload,
            response_payload=response,
            success=success,
            error_message=error_msg,
        )
        return response

    # ── 业务动作 ─────────────────────────────────────

    @traced
    def get_rack_recipe(self, rack_code, rack=None):
        payload = {'rack_code': rack_code}
        resp = map_pkg_type(self.client.get_rack_recipe(rack_code))
        return self._record(MesAction.GET_RACK_RECIPE, payload, resp, rack=rack)

    @traced
    def upload_product_barcode(self, product_code, rack_code, product=None, rack=None):
        payload = {'product_code': product_code, 'rack_code': rack_code}
        resp = self.client.upload_product_barcode(product_code, rack_code)
        return self._record(MesAction.UPLOAD_PRODUCT_BARCODE, payload, resp,
                            product=product, rack=rack)

    @traced
    def upload_boxing_result(self, payload, product=None, rack=None):
        resp = self.client.upload_boxing_result(payload)
        return self._record(MesAction.UPLOAD_BOXING_RESULT, payload, resp,
                            product=product, rack=rack)

    def upload_vision_result(self, payload, product=None, rack=None):
        resp = self.client.upload_vision_result(payload)
        return self._record(MesAction.UPLOAD_VISION_RESULT, payload, resp,
                            product=product, rack=rack)

    def upload_alarm(self, alarm_code, message, product=None, rack=None):
        payload = {'alarm_code': alarm_code, 'message': message}
        resp = self.client.upload_alarm(payload)
        return self._record(MesAction.UPLOAD_ALARM, payload, resp,
                            product=product, rack=rack)

    # ── 重传失败记录 ─────────────────────────────────

    @staticmethod
    def pending_retry_records(limit=100):
        """返回每组业务请求的最新失败记录，已被后续成功覆盖的不再重复补传。"""
        pending = []
        seen = set()
        records = (
            MesRecord.objects.select_related('product', 'rack')
            .order_by('-created_at', '-pk')
        )
        for record in records.iterator():
            key = (
                record.action,
                record.product_id,
                record.rack_id,
                json.dumps(record.request_payload, ensure_ascii=False, sort_keys=True, default=str),
            )
            if key in seen:
                continue
            seen.add(key)
            if not record.success:
                pending.append(record)
                if len(pending) >= limit:
                    break
        return pending

    def retry_record(self, record_id: int) -> dict:
        """
        按原始 request_payload 重新发送一次 MES 请求，
        并将重试结果追加为新的 MesRecord。
        """
        try:
            record = MesRecord.objects.get(pk=record_id)
        except MesRecord.DoesNotExist:
            return {'success': False, 'error': f'记录 #{record_id} 不存在'}

        from apps.devices.log_context import trace_scope
        with trace_scope((record.response_payload or {}).get('trace_id')):
            return self._retry_record_with_trace(record)

    def _retry_record_with_trace(self, record):
        from apps.devices.log_context import current_trace
        from apps.devices.listener_logs import event
        record_id = record.pk
        event('mes', '人工请求重试既有 MES 记录', '沿用原任务编号重试', '开始处理',
              event_code='mes.retry_requested', record_id=record_id)

        action = record.action
        payload = record.request_payload

        action_map = {
            MesAction.GET_RACK_RECIPE: lambda p: self.client.get_rack_recipe(
                p.get('rack_code', '')),
            MesAction.UPLOAD_PRODUCT_BARCODE: lambda p: self.client.upload_product_barcode(
                p.get('product_code', ''), p.get('rack_code', '')),
            MesAction.UPLOAD_BOXING_RESULT: lambda p: self.client.upload_boxing_result(p),
            MesAction.UPLOAD_VISION_RESULT: lambda p: self.client.upload_vision_result(p),
            MesAction.UPLOAD_ALARM: lambda p: self.client.upload_alarm(p),
        }

        handler = action_map.get(action)
        if handler is None:
            return {'success': False, 'error': f'不支持重传的动作: {action}'}

        remote_id = (record.response_payload or {}).get('gateway_request_id')
        if remote_id and hasattr(self.client, 'retry_request'):
            resp = self.client.retry_request(remote_id)
        else:
            resp = handler(payload)
        if action == MesAction.GET_RACK_RECIPE:
            resp = map_pkg_type(resp)
        resp = {**resp, 'trace_id': resp.get('trace_id') or current_trace()}
        new_record = MesRecord.objects.create(
            action=action,
            product=record.product,
            rack=record.rack,
            request_payload=payload,
            response_payload=resp,
            success=bool(resp.get('success')),
            error_message='' if resp.get('success') else resp.get('error', ''),
        )
        resp['record_id'] = new_record.pk
        event('mes', 'MES 重试已返回', '保存本次重试结果',
              '成功' if resp.get('success') else str(resp.get('error') or '等待或失败，查看返回状态'),
              level='INFO' if resp.get('success') else 'WARN' if resp.get('gateway_state') in ('pending','accepted','running','waiting_manual','unknown') else 'ERROR',
              event_code='mes.retry_result', record_id=record_id, new_record_id=new_record.pk)
        logger.info('[MES] 重传 action=%s record_id=%s -> new_id=%s success=%s',
                    action, record_id, new_record.pk, resp.get('success'))
        return resp

    # ── 统计 ─────────────────────────────────────────

    @staticmethod
    def get_stats(hours: int = 24) -> dict:
        """返回最近 N 小时内各动作的成功/失败统计。"""
        since = timezone.now() - timezone.timedelta(hours=hours)
        qs = MesRecord.objects.filter(created_at__gte=since)
        total = qs.count()
        success_count = qs.filter(success=True).count()
        fail_count = total - success_count

        by_action = (
            qs.values('action')
            .annotate(total=Count('id'),
                      ok=Count('id', filter=Q(success=True)),
                      fail=Count('id', filter=Q(success=False)))
            .order_by('action')
        )

        pending_retry = len(MesService.pending_retry_records(limit=10000))

        return {
            'hours': hours,
            'total': total,
            'success': success_count,
            'fail': fail_count,
            'success_rate': round(success_count / total * 100, 1) if total else 0,
            'pending_retry': pending_retry,
            'by_action': list(by_action),
        }
