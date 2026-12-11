"""MES page proxy for the paired external computer; credentials stay server-side."""
import json
import uuid
import requests
from django.http import JsonResponse
from django.shortcuts import render
from django.conf import settings
from pathlib import Path
from urllib.parse import urlsplit
from django.views.decorators.http import require_http_methods
from django.views.decorators.http import require_GET, require_POST
from mes_gateway_project.gateway import (
    DEFAULT_MES_TIMEOUT,
    MES_TIMEOUT_MAX,
    MES_TIMEOUT_MIN,
    configured_mes_timeout,
    parse_mes_timeout,
)
from . import remote_client
from .models import PkgTypeMapping

ACTIONS = ('GET_RACK_RECIPE', 'UPLOAD_PRODUCT_BARCODE', 'UPLOAD_BOXING_RESULT')


def _local_gateway_path():
    return Path(settings.DATA_DIR) / 'gateway.json'


def _is_external_gateway_host():
    return bool(getattr(settings, 'MES_ONLY_UI', False)) or _local_gateway_path().is_file()


def _read_local_mes_timeout():
    import deployment
    active = deployment.active_gateway()
    data_dir = Path(settings.DATA_DIR).resolve()
    if active is not None and active.directory.resolve() == data_dir:
        return configured_mes_timeout(active.config)
    gateway_path = _local_gateway_path()
    if gateway_path.is_file():
        cfg = json.loads(gateway_path.read_text(encoding='utf-8-sig'))
        if isinstance(cfg, dict):
            return configured_mes_timeout(cfg)
    return DEFAULT_MES_TIMEOUT


def _apply_local_mes_timeout(timeout, address, token):
    import deployment
    active = deployment.active_gateway()
    data_dir = Path(settings.DATA_DIR).resolve()
    if active is not None and active.directory.resolve() == data_dir:
        active.update_timeout(timeout)
        return
    gateway_path = _local_gateway_path()
    parsed = urlsplit(address)
    if parsed.hostname in ('127.0.0.1', 'localhost', '::1'):
        try:
            with requests.Session() as session:
                session.trust_env = False
                resp = session.post(
                    address.rstrip('/') + '/api/communication/config',
                    headers={'Authorization': 'Bearer ' + token},
                    json={'mes_timeout': timeout},
                    timeout=(1.5, 3),
                )
            if resp.ok:
                return
            if resp.status_code == 400:
                err = ''
                try:
                    err = resp.json().get('error', '')
                except ValueError:
                    pass
                raise ValueError(err or '外部网关拒绝该超时配置')
        except (OSError, requests.RequestException):
            pass
    if not gateway_path.is_file():
        raise ValueError('未找到本机 gateway.json 且本机网关未响应，无法保存 MES 响应超时')
    gw_cfg = json.loads(gateway_path.read_text(encoding='utf-8-sig'))
    if not isinstance(gw_cfg, dict):
        raise ValueError('gateway.json 格式无效')
    gw_cfg['mes_timeout'] = timeout
    temporary = gateway_path.with_name('gateway-' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_text(json.dumps(gw_cfg, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(gateway_path)
    finally:
        temporary.unlink(missing_ok=True)


def gateway_call(path, payload=None):
    cfg = remote_client.config()
    with requests.Session() as session:
        session.trust_env = False
        response = session.request('POST' if payload is not None else 'GET',
            cfg['gateway_url'].rstrip('/') + path,
            headers={'Authorization':'Bearer ' + cfg['token']}, json=payload, timeout=(3, 8))
        try:
            body = response.json()
        except ValueError:
            raise ValueError('外部电脑未返回有效 JSON，请检查网关地址和版本') from None
        if not response.ok:
            raise ValueError(body.get('error') or f'外部网关 HTTP {response.status_code}')
        return body


def read_body(request):
    if len(request.body) > 16384:
        raise ValueError('请求内容过大')
    body = json.loads(request.body or '{}')
    if not isinstance(body, dict):
        raise ValueError('请求必须是 JSON 对象')
    return body


@require_GET
def status(request):
    data = {'connected':False, 'tasks':[], 'events':[], 'outbox':[], 'modes':{},
            'mappings':list(PkgTypeMapping.objects.filter(enabled=True).values('pkg_type_code','rack_type','plc_value'))}
    try:
        cfg = remote_client.config()
        data['gateway_url'] = cfg['gateway_url']
        data['outbox'] = [{**row, 'payload':json.loads(row['payload']), 'result':json.loads(row['result'])}
                          for row in remote_client.rows()]
        data.update(gateway_call('/api/communication'), connected=True)
    except (OSError, ValueError, KeyError, requests.RequestException) as exc:
        data['error'] = str(exc)
    response = JsonResponse(data)
    response['Cache-Control'] = 'no-store'
    return response


@require_GET
def detail(request, task_id):
    task_id = str(task_id)
    task, events = remote_client.task_detail(task_id)
    warning = ''
    try:
        remote = gateway_call('/api/communication/tasks/' + task_id)
        task = task or remote.get('task')
        events.extend(remote.get('events', []))
    except (OSError, ValueError, KeyError, requests.RequestException) as exc:
        warning = '外部电脑日志暂时无法读取：' + str(exc)
    response = JsonResponse({'success': True, 'task': task,
                             'events': sorted(events, key=lambda item: item['created']),
                             'warning': warning})
    response['Cache-Control'] = 'no-store'
    return response


@require_POST
def control(request):
    try:
        body = read_body(request)
        operation = body.get('operation')
        if operation == 'mode':
            result = gateway_call('/api/communication/mode', {'action':body.get('action'), 'mode':body.get('mode')})
        elif operation == 'reply':
            result = gateway_call('/api/communication/reply', {'id':body.get('id'),
                'action':body.get('action'), 'result':body.get('result')})
        elif operation == 'send':
            action = body.get('action')
            if action not in ACTIONS:
                raise ValueError('请选择三个业务接口之一')
            from apps.core.barcode_validator import validate_rack_barcode, validate_product_barcode
            rack = validate_rack_barcode(body.get('rack_code')).raise_if_invalid()
            payload = {'rack_code':rack, '_source':'communication_debug'}
            if action == 'UPLOAD_PRODUCT_BARCODE':
                payload['product_code'] = validate_product_barcode(body.get('product_code'), check_db_duplicate=False).raise_if_invalid()
            # Durable requests remain queued when the paired computer is offline.
            if not isinstance(body.get('request_id'), str):
                raise ValueError('调试请求编号无效')
            key = 'communication-debug:' + str(uuid.UUID(body['request_id']))
            with remote_client.database() as db:
                old = db.execute('SELECT action,payload FROM tasks WHERE business_key=?', (key,)).fetchone()
                if old and (old['action'] != action or json.loads(old['payload']) != payload):
                    raise ValueError('重试请求编号不能更换接口或条码')
            task_id = remote_client.submit(action, payload, key)
            result = {'success':True, 'id':task_id, 'message':'请求已记录，等待 HTTP 同步；请在通信记录查看结果'}
        else:
            raise ValueError('未知通信操作')
        return JsonResponse(result)
    except (OSError, ValueError, KeyError, TypeError, requests.RequestException) as exc:
        return JsonResponse({'success':False, 'error':str(exc)}, status=400)


@require_GET
def page(request):
    return render(request, 'mes/communication_page.html')


@require_http_methods(['GET', 'POST'])
def connection_config(request):
    path = Path(settings.DATA_DIR) / 'agv_gateway.json'
    try:
        current = json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}
        if not isinstance(current, dict):
            raise ValueError('本机配置格式无效')
        external_host = _is_external_gateway_host()
        if request.method == 'GET':
            payload = {
                'success': True,
                'gateway_url': current.get('gateway_url', 'http://192.168.3.10:8001'),
                'token_configured': bool(current.get('token')),
                'mes_timeout_configurable': external_host,
            }
            if external_host:
                payload.update(
                    mes_timeout=_read_local_mes_timeout(),
                    mes_timeout_min=MES_TIMEOUT_MIN,
                    mes_timeout_max=MES_TIMEOUT_MAX,
                    mes_timeout_default=DEFAULT_MES_TIMEOUT,
                )
            response = JsonResponse(payload)
            response['Cache-Control'] = 'no-store'
            return response
        body = read_body(request)
        address = str(body.get('gateway_url', '')).strip().rstrip('/')
        parsed = urlsplit(address)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment or any(c.isspace() for c in address)):
            raise ValueError('请输入有效的 HTTP 地址和端口，例如 http://192.168.3.10:8001')
        if parsed.port is None or parsed.port < 1:
            raise ValueError('请填写通信端口，例如 8001')
        token = body.get('token')
        if token is not None and not isinstance(token, str):
            raise ValueError('配对认证格式无效')
        token = (token or '').strip() or current.get('token', '')
        if not isinstance(token, str) or not 24 <= len(token) <= 4096 or any(c.isspace() for c in token):
            raise ValueError('请填写与外部电脑一致的配对认证，至少 24 个字符')
        has_timeout = 'mes_timeout' in body and body['mes_timeout'] not in (None, '')
        mes_timeout = None
        if has_timeout:
            if not external_host:
                raise ValueError('仅外部电脑支持修改 MES 响应超时')
            mes_timeout = parse_mes_timeout(body['mes_timeout'])
        updated = dict(current, gateway_url=address, token=token)
        if mes_timeout is not None:
            _apply_local_mes_timeout(mes_timeout, address, token)
            prev_wait = current.get('wait_seconds', 45)
            try:
                prev_wait = int(prev_wait)
            except (TypeError, ValueError):
                prev_wait = 45
            updated['wait_seconds'] = max(prev_wait, mes_timeout + 10)
        else:
            updated.setdefault('wait_seconds', 45)
        temporary = path.with_name('agv-gateway-' + uuid.uuid4().hex + '.tmp')
        try:
            temporary.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding='utf-8')
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        remote_client.start_worker()
        remote_client._wake.set()
        resp = {
            'success': True,
            'gateway_url': address,
            'message': (f'配置已保存，MES 响应超时（{mes_timeout}s）已立即生效。'
                        if mes_timeout is not None
                        else '配置已保存，后续通信使用新地址。首次配置后请重启程序。'),
        }
        if mes_timeout is not None:
            resp['mes_timeout'] = mes_timeout
        return JsonResponse(resp)
    except (OSError, ValueError, TypeError) as exc:
        return JsonResponse({'success': False, 'error': str(exc)}, status=400)
