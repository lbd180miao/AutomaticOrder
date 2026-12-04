"""Local binding synchronization, boxing quantity validation, and manual sealing."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import logging
import threading
from weakref import WeakValueDictionary
from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.core.barcode_validator import validate_product_barcode, validate_rack_barcode
from apps.devices.listener_logs import event as log_event
from apps.production.models import Product, Rack
from .models import LocalBinding
from .services import MesService

logger = logging.getLogger(__name__)
_SEAL_LOCKS_GUARD = threading.Lock()
_SEAL_LOCKS = WeakValueDictionary()


def _acquire_seal_lock(binding_id: int) -> threading.Lock | None:
    with _SEAL_LOCKS_GUARD:
        lock = _SEAL_LOCKS.setdefault(binding_id, threading.Lock())
    if not lock.acquire(blocking=False):
        return None
    return lock


def _to_int(value: Any, *, minimum: int = 0) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip())
        if not number.is_finite() or number < minimum or number != number.to_integral_value():
            return None
        return int(number)
    except (InvalidOperation, ValueError):
        return None



def _to_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered == 'true':
            return True
        if lowered == 'false':
            return False
    return None


def extract_mes_quantities(response: dict | None) -> dict[str, Any]:
    """Extract normalized HUQty / HUMaxQty / IsFull / IsSealed from MES responses."""
    response = response or {}
    inner = response.get('mes_data') if isinstance(response.get('mes_data'), dict) else {}

    raw_hu_qty = response.get('hu_qty', inner.get('HUQty'))
    raw_hu_max = response.get('hu_max_qty', inner.get('HUMaxQty'))
    raw_is_full = response.get('is_full', inner.get('IsFull'))
    raw_is_sealed = response.get('is_sealed', inner.get('IsSealed'))

    return {
        'hu_qty': _to_int(raw_hu_qty, minimum=0),
        'hu_max_qty': _to_int(raw_hu_max, minimum=1),
        'is_full': _to_bool(raw_is_full),
        'is_sealed': _to_bool(raw_is_sealed),
    }


def sync_mes_parameters(binding: LocalBinding, response: dict | None) -> None:
    """Merge only supplied MES values into this exact rack round, never infer counts."""
    response = response or {}
    inner = response.get('mes_data') or {}
    if not isinstance(inner, dict):
        inner = {}
    returned_rack = inner.get('RackCode') or response.get('rack_code') or response.get('RackCode')
    if returned_rack and str(returned_rack).strip() != binding.rack_code:
        return
    updates = {}
    for alias, key, field, numeric in (
        ('part_no', 'PartNo', 'mes_part_no', False),
        ('pkg_type_code', 'PkgTypeCode', 'mes_pkg_type_code', False),
        ('hu_qty', 'HUQty', 'mes_hu_qty', True),
        ('hu_max_qty', 'HUMaxQty', 'mes_hu_max_qty', True),
    ):
        value = inner.get(key, response.get(key, response.get(alias)))
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        value = _to_int(value) if numeric else str(value).strip()
        if value is not None:
            updates[field] = value
    if updates:
        LocalBinding.objects.filter(pk=binding.pk).update(**updates, updated_at=timezone.now())
        for field, value in updates.items():
            setattr(binding, field, value)


def _dedupe_codes(codes) -> list[str]:
    result = []
    seen = set()
    for item in codes or ():
        code = str(item or '').strip()
        if code and code not in seen:
            seen.add(code)
            result.append(code)
    return result


def _log_binding_snapshot(binding: LocalBinding, *, success: bool, operation: str,
                          error: str = '', product_code: str = '') -> None:
    """Keep the complete round ledger in durable log context, without previews."""
    codes = _dedupe_codes(
        list(binding.product_codes or []) + list(binding.bound_product_codes or [])
        + list(binding.manual_product_codes or []) + list(binding.failed_product_codes or [])
        + ([product_code] if product_code else [])
    )
    log_event(
        'mes', f'料框码：{binding.rack_code or "空"}；{operation}{"成功" if success else "失败"}',
        f'记录本轮所有产品条码（{len(codes)} 件）：' + ('、'.join(codes) or '无'),
        f'区位号：{binding.bin_code}' if success else error,
        level='INFO' if success else 'ERROR',
        event_code=('mes.boxing_ok' if success else 'mes.boxing_failed')
        if operation == '封箱' else 'mes.binding_failed',
        binding_id=binding.pk, rack_code=binding.rack_code, rack_round=binding.rack_round,
        product_codes=codes, bound_product_codes=list(binding.bound_product_codes or []),
        failed_product_codes=list(binding.failed_product_codes or []),
        current_product_code=product_code, bin_code=binding.bin_code, error=error,
    )


def get_or_create_round_binding(rack_code: str, rack_round: str = '') -> LocalBinding:
    """Resolve the LocalBinding ledger row for a specific station rack round.

    Historical OK rows are never overwritten when a rack barcode is reused.
    """
    rack_code = str(rack_code or '').strip()
    rack_round = str(rack_round or '').strip()
    if rack_round:
        existing = LocalBinding.objects.filter(rack_round=rack_round).order_by('-pk').first()
        if existing is not None:
            if rack_code and existing.rack_code != rack_code:
                existing.rack_code = rack_code
                existing.save(update_fields=['rack_code', 'updated_at'])
            return existing
        return LocalBinding.objects.create(
            rack_code=rack_code,
            rack_round=rack_round,
            seal_status=LocalBinding.SealStatus.UNSEALED,
        )

    if rack_code:
        existing = (
            LocalBinding.objects.filter(rack_code=rack_code)
            .exclude(seal_status=LocalBinding.SealStatus.OK)
            .order_by('-updated_at', '-pk')
            .first()
        )
        if existing is not None:
            return existing
    return LocalBinding.objects.create(
        rack_code=rack_code,
        rack_round='',
        seal_status=LocalBinding.SealStatus.UNSEALED,
    )


def stage_local_product(rack_code: str, rack_round: str, product_code: str) -> LocalBinding:
    """Persist a scanned product barcode locally into the round's LocalBinding ledger.

    Works with or without a rack_code. Only appends to product_codes (never
    bound_product_codes), so MES binding status remains accurate until 20260802 succeeds.
    """
    binding = get_or_create_round_binding(rack_code, rack_round)
    product_code = str(product_code or '').strip()
    if product_code:
        products = _dedupe_codes(list(binding.product_codes or []) + [product_code])
        if products != (binding.product_codes or []):
            binding.product_codes = products
            binding.save(update_fields=['product_codes', 'updated_at'])
    return binding


def sync_rack_queried(rack_code: str, rack_round: str, response: dict | None, *, recipe=None) -> LocalBinding:
    """Record or refresh a station round when MES 20260801 succeeds."""
    binding = get_or_create_round_binding(rack_code, rack_round)
    sync_mes_parameters(binding, response)
    info = extract_mes_quantities(response)
    changed_fields = []

    if info['hu_qty'] is not None and binding.mes_hu_qty != info['hu_qty']:
        binding.mes_hu_qty = info['hu_qty']
        changed_fields.append('mes_hu_qty')

    expected = info['hu_max_qty']
    if expected is None and recipe is not None and getattr(recipe, 'total_quantity', 0):
        expected = int(recipe.total_quantity)
    if expected and binding.expected_quantity != expected:
        binding.expected_quantity = expected
        changed_fields.append('expected_quantity')

    if binding.seal_status != LocalBinding.SealStatus.OK:
        if binding.seal_status != LocalBinding.SealStatus.UNSEALED:
            binding.seal_status = LocalBinding.SealStatus.UNSEALED
            changed_fields.append('seal_status')
        if binding.seal_error:
            binding.seal_error = ''
            changed_fields.append('seal_error')

    if changed_fields:
        binding.save(update_fields=changed_fields + ['updated_at'])
    return binding


def sync_product_bound(
    rack_code: str,
    rack_round: str,
    product_code: str,
    response: dict | None,
    *,
    success: bool,
) -> LocalBinding:
    """Sync single-product MES 20260802 result into the round's LocalBinding."""
    binding = get_or_create_round_binding(rack_code, rack_round)
    sync_mes_parameters(binding, response)
    product_code = str(product_code or '').strip()
    changed_fields = []

    if product_code:
        products = _dedupe_codes(list(binding.product_codes or []) + [product_code])
        if products != (binding.product_codes or []):
            binding.product_codes = products
            changed_fields.append('product_codes')

    if success and product_code:
        bound = _dedupe_codes(list(binding.bound_product_codes or []) + [product_code])
        if bound != (binding.bound_product_codes or []):
            binding.bound_product_codes = bound
            changed_fields.append('bound_product_codes')

        info = extract_mes_quantities(response)
        if info['hu_qty'] is not None:
            binding.mes_hu_qty = info['hu_qty']
            changed_fields.append('mes_hu_qty')

        if info['hu_max_qty'] is not None and binding.expected_quantity != info['hu_max_qty']:
            binding.expected_quantity = info['hu_max_qty']
            changed_fields.append('expected_quantity')
        if binding.seal_status == LocalBinding.SealStatus.UNSEALED and binding.seal_error:
            binding.seal_error = ''
            changed_fields.append('seal_error')
    elif not success and product_code:
        binding.failed_product_codes = _dedupe_codes(list(binding.failed_product_codes or []) + [product_code])
        changed_fields.append('failed_product_codes')
        err = (response or {}).get('error') or 'MES 单件绑定失败'
        note = f'产品条码 {product_code} 绑定失败：{err}'
        if binding.seal_error != note:
            binding.seal_error = note
            changed_fields.append('seal_error')

    if changed_fields:
        binding.save(update_fields=changed_fields + ['updated_at'])
    if not success:
        _log_binding_snapshot(binding, success=False, operation='绑定',
                              error=(response or {}).get('error') or 'MES 单件绑定失败',
                              product_code=product_code)
    return binding


def validate_boxing_readiness(
    binding: LocalBinding,
    *,
    mes_check_resp: dict | None = None,
    has_unresolved_mark_error: bool = False,
    pending_error_detail: str = '',
    force_partial: bool = False,
    manual_recovery: bool = False,
) -> tuple[bool, str, dict[str, Any]]:
    """Validate whether a rack binding is ready to invoke MES 20260803 sealing."""
    info = extract_mes_quantities(mes_check_resp)
    local_bound_qty = len(_dedupe_codes(binding.bound_product_codes))
    mes_hu_qty = info['hu_qty'] if info['hu_qty'] is not None else binding.mes_hu_qty
    expected_qty = info['hu_max_qty'] or int(binding.expected_quantity or 0)
    actual_qty = mes_hu_qty if mes_hu_qty is not None else local_bound_qty
    pending_codes = binding.manual_pending_codes if manual_recovery else binding.pending_product_codes

    meta = {
        'actual_qty': actual_qty,
        'local_bound_qty': local_bound_qty,
        'mes_hu_qty': mes_hu_qty,
        'expected_qty': expected_qty,
        'pending_count': len(pending_codes),
        'can_force_partial': False,
    }

    if mes_check_resp is not None:
        if info['is_sealed'] is True:
            return False, 'MES 显示该料架已封箱（IsSealed=true），禁止重复封箱，请人工核对区位号', meta
        if not mes_check_resp.get('success'):
            return False, mes_check_resp.get('error') or 'MES 待装箱校验未通过', meta

    if has_unresolved_mark_error:
        return False, pending_error_detail or '本轮存在未解决的产品条码绑定异常，请补绑或核对后再封箱', meta

    if pending_codes:
        preview = '、'.join(pending_codes[:3]) + (' 等' if len(pending_codes) > 3 else '')
        return False, f'仍有 {len(pending_codes)} 件产品条码尚未绑定 MES（{preview}），请先完成绑定', meta

    if actual_qty <= 0:
        return False, '未绑定任何产品条码（已绑 0 件），禁止空框封箱', meta

    if expected_qty > 0:
        if actual_qty < expected_qty and not force_partial:
            shortage = expected_qty - actual_qty
            meta['can_force_partial'] = True
            return (
                False,
                f'绑定数量不足：已绑 {actual_qty} / 期望 {expected_qty}（缺 {shortage} 件），请补全产品条码后点击手动封箱',
                meta,
            )
        if actual_qty > expected_qty:
            return (
                False,
                f'绑定数量超出料架容量：已绑 {actual_qty} / 期望 {expected_qty}，请人工核对 MES 绑定记录',
                meta,
            )
    elif info['is_full'] is False and not force_partial:
        meta['can_force_partial'] = True
        return False, 'MES 返回该料架尚未装满（IsFull=false），请补全产品条码后点击手动封箱', meta

    return True, '', meta


def mark_boxing_result(
    binding: LocalBinding,
    *,
    success: bool,
    bin_code: str = '',
    error: str = '',
) -> LocalBinding:
    """Update a LocalBinding row's seal_status (OK / NG) and bin_code after boxing check/call."""
    if success:
        binding.bin_code = str(bin_code or '').strip()
        binding.seal_status = LocalBinding.SealStatus.OK
        binding.seal_error = ''
    else:
        binding.seal_status = LocalBinding.SealStatus.NG
        binding.seal_error = str(error or '封箱校验或调用失败').strip()
    binding.save(update_fields=['bin_code', 'seal_status', 'seal_error', 'updated_at'])
    _log_binding_snapshot(binding, success=success, operation='封箱', error=binding.seal_error)
    return binding


def _sync_cycle_on_manual_seal(binding: LocalBinding, bin_code: str) -> None:
    """Reflect a successful manual seal back into the matching active StationCycle if present."""
    if not binding.rack_round:
        return
    try:
        from apps.workflow.models import StationCycle
        # Historical manual seals must never be attached to an unrelated cycle.
        cycle = StationCycle.objects.filter(
            io_state__active_rack_round=binding.rack_round,
            rack__rack_code=binding.rack_code,
        ).order_by('-created_at').first()
        if not cycle:
            return
        io_state = dict(cycle.io_state or {})
        boxing_results = dict(io_state.get('boxing_results') or {})
        rack = Rack.objects.filter(rack_code=binding.rack_code).first()
        boxing_results[binding.rack_round] = {
            'rack_id': rack.pk if rack else None,
            'rack_code': binding.rack_code,
            'bin_code': bin_code,
            'completed_at': timezone.now().isoformat(),
            'manual_seal': True,
        }
        io_state['boxing_results'] = boxing_results
        round_products = dict(io_state.get('round_products') or {})
        round_products[binding.rack_round] = list(binding.bound_product_codes or [])
        io_state['round_products'] = round_products

        # Clear stale boxing/mark channel errors belonging to this round.
        channel_errors = dict(io_state.get('channel_errors') or {})
        for key in list(channel_errors.keys()):
            err_pending = (channel_errors.get(key) or {}).get('pending') or {}
            if err_pending.get('data', {}).get('rack_round') == binding.rack_round:
                channel_errors.pop(key, None)
        io_state['channel_errors'] = channel_errors

        update_fields = ['io_state', 'updated_at']
        cycle.io_state = io_state
        if io_state.get('active_rack_round') == binding.rack_round:
            cycle.bin_code = bin_code
            cycle.bound_product_codes = list(binding.bound_product_codes or [])
            cycle.loaded_quantity = len(cycle.bound_product_codes)
            cycle.mes_upload_success = True
            update_fields.extend(['bin_code', 'bound_product_codes', 'loaded_quantity', 'mes_upload_success'])
        cycle.save(update_fields=update_fields)
    except Exception:
        logger.exception('同步手动封箱结果到工位周期失败 binding_id=%s', binding.pk)


def manual_seal_binding(
    binding_id: int,
    *,
    force_partial: bool = False,
    partial_reason: str = '',
    mes_service: MesService | None = None,
) -> dict[str, Any]:
    """Execute manual seal workflow for a LocalBinding row:

    1. Verify row is not already sealed (OK).
    2. Pre-check rack via MES 20260801 (detect already-sealed / refresh HUQty & HUMaxQty).
    3. Sequentially bind every new/unbound product barcode via MES 20260802, persisting progress.
    4. Validate bound quantity against expected capacity (unless confirmed tail-box force_partial).
    5. Invoke MES 20260803 to seal and obtain BinCode, updating seal_status to OK or NG.
    """
    lock = _acquire_seal_lock(binding_id)
    if lock is None:
        return {
            'success': False,
            'status_code': 409,
            'error': '该料框正在执行手动封箱，请稍候不要重复点击',
        }
    try:
        return _manual_seal_binding_locked(
            binding_id,
            force_partial=force_partial,
            partial_reason=partial_reason,
            mes_service=mes_service,
        )
    finally:
        lock.release()


def _manual_seal_binding_locked(
    binding_id: int,
    *,
    force_partial: bool = False,
    partial_reason: str = '',
    mes_service: MesService | None = None,
) -> dict[str, Any]:
    with transaction.atomic():
        binding = LocalBinding.objects.select_for_update().filter(pk=binding_id).first()
        if binding is None:
            return {'success': False, 'status_code': 404, 'error': '该绑定记录不存在'}
        if binding.seal_status == LocalBinding.SealStatus.OK:
            return {
                'success': False,
                'status_code': 400,
                'seal_status': binding.seal_status,
                'error': '该料框已封箱（OK），禁止重复封箱',
            }

    if not str(binding.rack_code or '').strip():
        return {
            'success': False,
            'status_code': 400,
            'seal_status': binding.seal_status,
            'error': '该暂存记录尚未录入料框码，请先点击「编辑」填写料框码后再执行手动封箱',
        }

    rack_val = validate_rack_barcode(binding.rack_code)
    if not rack_val.is_valid:
        mark_boxing_result(binding, success=False, error=rack_val.error_message)
        return _seal_response(binding, success=False, error=rack_val.error_message)
    rack_code = rack_val.cleaned_code

    pending_codes = binding.manual_pending_codes
    for code in pending_codes:
        prod_val = validate_product_barcode(code, rack_code=rack_code, check_db_duplicate=False)
        if not prod_val.is_valid:
            err = f'产品条码 {code} 格式无效：{prod_val.error_message}'
            mark_boxing_result(binding, success=False, error=err)
            return _seal_response(binding, success=False, error=err)

    if force_partial and len(str(partial_reason or '').strip()) < 2:
        return {
            'success': False,
            'status_code': 400,
            'seal_status': binding.seal_status,
            'error': '尾数强制封箱请填写原因（至少 2 个字）',
        }

    mes_svc = mes_service or MesService()
    rack_obj = Rack.objects.filter(rack_code=rack_code).first()

    # Step 1: Pre-check MES 20260801 (read-only) to confirm rack state and real HUQty/HUMaxQty.
    check_resp = mes_svc.get_rack_recipe(rack_code, rack=rack_obj)
    sync_mes_parameters(binding, check_resp)
    check_info = extract_mes_quantities(check_resp)
    changed = []
    if check_info['hu_qty'] is not None:
        binding.mes_hu_qty = check_info['hu_qty']
        changed.append('mes_hu_qty')
    if check_info['hu_max_qty'] is not None:
        binding.expected_quantity = check_info['hu_max_qty']
        changed.append('expected_quantity')
    if changed:
        binding.save(update_fields=changed + ['updated_at'])

    if check_info['is_sealed'] is True:
        err = 'MES 显示该料架已封箱（IsSealed=true），禁止重复封箱，请人工核对区位号'
        mark_boxing_result(binding, success=False, error=err)
        return _seal_response(binding, success=False, error=err)

    if not check_resp.get('success'):
        err = f'封箱前校验料架失败：{check_resp.get("error") or "MES 返回失败"}'
        mark_boxing_result(binding, success=False, error=err)
        return _seal_response(binding, success=False, error=err)

    # Step 2: Bind only newly added / not-yet-bound product barcodes sequentially via 20260802.
    newly_bound: list[str] = []
    bind_errors: list[tuple[str, str]] = []
    latest_mes_resp: dict[str, Any] = check_resp
    if rack_obj is None and pending_codes:
        rack_obj, _ = Rack.objects.get_or_create(rack_code=rack_code)

    for code in pending_codes:
        product_obj, _ = Product.objects.get_or_create(product_code=code)

        bind_resp = mes_svc.upload_product_barcode(code, rack_code, product=product_obj, rack=rack_obj)
        sync_mes_parameters(binding, bind_resp)
        if not bind_resp.get('success'):
            gw_state = bind_resp.get('gateway_state')
            detail = bind_resp.get('error') or 'MES 条码绑定失败'
            if gw_state == 'unknown':
                err = f'产品条码 {code} 绑定结果未知（{detail}），已中止封箱，请核对 MES 后再试'
            else:
                err = f'产品条码 {code} 绑定 MES 失败：{detail}'
            binding.failed_product_codes = _dedupe_codes(list(binding.failed_product_codes or []) + [code])
            binding.save(update_fields=['failed_product_codes', 'updated_at'])
            _log_binding_snapshot(binding, success=False, operation='绑定',
                                  error=err, product_code=code)
            bind_errors.append((code, err))
            if gw_state != 'unknown':
                continue
            mark_boxing_result(binding, success=False, error=err)
            return _seal_response(binding, success=False, error=err,
                                  newly_bound=newly_bound, failed_code=code)

        newly_bound.append(code)
        if rack_obj is not None and product_obj.rack_id != rack_obj.pk:
            product_obj.rack = rack_obj
            product_obj.save(update_fields=['rack', 'updated_at'])
        latest_mes_resp = bind_resp
        updated_bound = _dedupe_codes(list(binding.bound_product_codes or []) + [code])
        binding.bound_product_codes = updated_bound
        update_fields = ['bound_product_codes', 'updated_at']

        bind_info = extract_mes_quantities(bind_resp)
        if bind_info['hu_qty'] is not None:
            binding.mes_hu_qty = bind_info['hu_qty']
            update_fields.append('mes_hu_qty')

        if bind_info['hu_max_qty'] is not None:
            binding.expected_quantity = bind_info['hu_max_qty']
            update_fields.append('expected_quantity')
        binding.save(update_fields=update_fields)

    if bind_errors:
        error = '；'.join(detail for _, detail in bind_errors) + '；请人工处理异常条码，补录后再次手动封箱'
        mark_boxing_result(binding, success=False, error=error)
        return _seal_response(binding, success=False, error=error,
                              newly_bound=newly_bound, failed_code=bind_errors[0][0])

    # Step 3: Validate quantity before triggering 20260803.
    ready, reason, meta = validate_boxing_readiness(
        binding,
        mes_check_resp=latest_mes_resp,
        force_partial=force_partial,
        manual_recovery=True,
    )
    if not ready:
        mark_boxing_result(binding, success=False, error=reason)
        return _seal_response(
            binding,
            success=False,
            error=reason,
            newly_bound=newly_bound,
            meta=meta,
        )

    # Step 4: Trigger MES 20260803 sealing and verify returned BinCode & RackCode.
    if rack_obj is None:
        rack_obj = Rack.objects.filter(rack_code=rack_code).first()
    seal_payload = {'rack_code': rack_code}
    seal_resp = mes_svc.upload_boxing_result(seal_payload, rack=rack_obj)
    sync_mes_parameters(binding, seal_resp)
    if not seal_resp.get('success'):
        gw_state = seal_resp.get('gateway_state')
        detail = seal_resp.get('error') or 'MES 封箱接口调用失败'
        if gw_state == 'unknown':
            err = f'封箱提交结果未知（{detail}），请先核对 MES，切勿盲目重复封箱'
        else:
            err = f'MES 封箱失败：{detail}'
        mark_boxing_result(binding, success=False, error=err)
        return _seal_response(binding, success=False, error=err, newly_bound=newly_bound, meta=meta)

    bin_code = str(
        seal_resp.get('bin_code')
        or (seal_resp.get('mes_data') or {}).get('BinCode')
        or ''
    ).strip()
    if not bin_code:
        err = 'MES 封箱已返回但缺少区位号，请核对 MES 后再确认，不重复封箱'
        mark_boxing_result(binding, success=False, error=err)
        return _seal_response(binding, success=False, error=err, newly_bound=newly_bound, meta=meta)

    returned_rack = str(
        seal_resp.get('rack_code')
        or (seal_resp.get('mes_data') or {}).get('RackCode')
        or ''
    ).strip()
    if returned_rack and returned_rack != rack_code:
        err = f'MES 返回料框码（{returned_rack}）与请求料框码（{rack_code}）不一致，区位号未绑定'
        mark_boxing_result(binding, success=False, error=err)
        return _seal_response(binding, success=False, error=err, newly_bound=newly_bound, meta=meta)

    mark_boxing_result(binding, success=True, bin_code=bin_code)
    _sync_cycle_on_manual_seal(binding, bin_code)
    log_event(
        'mes',
        f'手动封箱成功：料框 {rack_code}',
        f'新增绑定 {len(newly_bound)} 件，区位号 {bin_code}' + (f'（尾数强制封箱：{partial_reason.strip()}）' if force_partial else ''),
        '封箱状态已更新为 OK',
        event_code='mes.manual_seal_ok',
        rack_code=rack_code,
        bin_code=bin_code,
        newly_bound_count=len(newly_bound),
        force_partial=force_partial,
    )
    return _seal_response(
        binding,
        success=True,
        message=(
            f'手动封箱成功（OK）：新增绑定 {len(newly_bound)} 件，区位号 {bin_code}'
            if newly_bound
            else f'手动封箱成功（OK）：区位号 {bin_code}'
        ),
        newly_bound=newly_bound,
        meta=meta,
    )


def _seal_response(
    binding: LocalBinding,
    *,
    success: bool,
    message: str = '',
    error: str = '',
    newly_bound: list[str] | None = None,
    failed_code: str = '',
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    meta = meta or {}
    return {
        'success': success,
        'id': binding.pk,
        'rack_code': binding.rack_code,
        'bin_code': binding.bin_code,
        'seal_status': binding.seal_status,
        'seal_status_label': binding.get_seal_status_display(),
        'seal_error': binding.seal_error,
        'bound_count': binding.effective_bound_count,
        'expected_quantity': binding.expected_quantity,
        'pending_count': len(binding.manual_pending_codes),
        'newly_bound': newly_bound or [],
        'failed_code': failed_code,
        'can_force_partial': bool(meta.get('can_force_partial', False)),
        'message': message,
        'error': error or binding.seal_error,
    }
