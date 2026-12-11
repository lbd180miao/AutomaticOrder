"""Persist explicit default choices independently of recipe copies and names."""
from django.http import JsonResponse
from django.views.decorators.http import require_http_methods
import json
from django.db import transaction

from .models import PlcVisionDefaults, RackLocationRecipe


def validate_slot(value):
    if isinstance(value, bool) or str(value) not in ('1', '2'):
        raise ValueError('料框编号必须为 1 或 2')
    return int(value)


def get_default_recipe(kind, rack_slot=None):
    if kind != 'rack':
        raise ValueError('2D 配方已移除，连续检测不使用 PLC 配方')
    defaults = PlcVisionDefaults.objects.select_related('rack_recipe', 'rack_recipe_2').filter(pk=1).first()
    return resolve_default_recipe(defaults, rack_slot)


def resolve_default_recipe(defaults, rack_slot=None):
    slot = rack_slot if rack_slot is not None else (defaults.active_rack_slot if defaults else 1)
    if slot is None or slot == 0:
        raise ValueError('当前工作料框不唯一，无法确定自动匹配配方，请确认料框工作信号')
    slot = validate_slot(slot)
    recipe = getattr(defaults, 'rack_recipe' if slot == 1 else 'rack_recipe_2', None)
    if recipe is not None and not recipe.enabled:
        raise ValueError(f'料框{slot}自动匹配配方已禁用，请整理对应层数的启用配方后重新读取料框码')
    if recipe is None:
        raise ValueError(f'料框{slot}尚未匹配有效配方，请检查对应层数的启用配方并重新读取料框码')
    return recipe


def set_active_rack_slot(slot, *, ownership_held=False):
    """Persist the PLC-selected slot without overwriting either recipe choice."""
    if slot is not None:
        slot = validate_slot(slot)
    defaults, _ = PlcVisionDefaults.objects.get_or_create(pk=1)
    if defaults.active_rack_slot != slot:
        PlcVisionDefaults.objects.filter(pk=1).update(active_rack_slot=slot)
        from .foam_live import retry_automatic_after_recipe_change
        transaction.on_commit(
            lambda: retry_automatic_after_recipe_change(
                ownership_held=ownership_held, source='slot',
            )
        )


@require_http_methods(['GET', 'POST'])
def api_plc_defaults(request):
    from .recipe_paths import get_global_storage_paths, update_global_storage_paths
    if request.method == 'POST':
        try:
            data = json.loads(request.body or '{}')
            kind = data.get('kind')
            if kind == 'storage_paths':
                if 'history_3d_dir' not in data and 'video_2d_dir' not in data and 'log_dir' not in data:
                    raise ValueError('请至少提供 3D、2D 或日志保存路径')
                update_global_storage_paths(
                    history_3d_dir=data.get('history_3d_dir') if 'history_3d_dir' in data else None,
                    video_2d_dir=data.get('video_2d_dir') if 'video_2d_dir' in data else None,
                    log_dir=data.get('log_dir') if 'log_dir' in data else None,
                    sync_recipes=True,
                )
            elif kind == 'rack':
                if 'recipe_id' not in data:
                    raise ValueError('缺少 recipe_id；清空默认配方请显式传 null')
                slot = validate_slot(data.get('rack_slot', 1))
                raw_id = data.get('recipe_id')
                recipe = None
                if raw_id is not None:
                    if isinstance(raw_id, bool) or not str(raw_id).isdigit() or not 0 < int(raw_id) <= 9223372036854775807:
                        raise ValueError('配方编号必须为正整数；清空默认配方请传 null')
                    recipe = RackLocationRecipe.objects.filter(pk=int(raw_id), enabled=True).first()
                    if recipe is None:
                        return JsonResponse({'success': False, 'error': '配方不存在或已禁用，请重新选择'}, status=404)
                # Selecting a recipe only persists a choice. Automatic positioning
                # and PLC publication validate their own requirements when executed.
                PlcVisionDefaults.objects.update_or_create(pk=1, defaults={'rack_recipe' if slot == 1 else 'rack_recipe_2': recipe})
                if recipe is not None:
                    from .foam_live import retry_automatic_after_recipe_change
                    transaction.on_commit(retry_automatic_after_recipe_change)
            else:
                raise ValueError('未知配方类型')
        except (ValueError, TypeError, AttributeError) as exc:
            return JsonResponse({'success': False, 'error': str(exc)}, status=400)
    defaults = PlcVisionDefaults.objects.filter(pk=1).first()
    storage = get_global_storage_paths()
    return JsonResponse({'success': True,
                         'rack_recipe_id': defaults.rack_recipe_id if defaults else None,
                         'rack_recipe_2_id': defaults.rack_recipe_2_id if defaults else None,
                         'active_rack_slot': defaults.active_rack_slot if defaults else 1,
                         **storage})


def clear_recipe_for_rack_slot(rack_slot):
    """Clear the selected automatic recipe for a rack slot so an unresolved rack cannot reuse a stale recipe."""
    slot = validate_slot(rack_slot)
    field = 'rack_recipe' if slot == 1 else 'rack_recipe_2'
    PlcVisionDefaults.objects.update_or_create(pk=1, defaults={field: None})


def select_recipe_for_rack_type(rack_type, rack_slot):
    """Select the unique enabled layer recipe for the rack whose barcode was read."""
    from apps.mes.rack_types import layer_count
    slot = validate_slot(rack_slot)
    layers = layer_count(rack_type)
    field = 'rack_recipe' if slot == 1 else 'rack_recipe_2'
    candidates = list(RackLocationRecipe.objects.filter(enabled=True, layer_count=layers)[:2]) if layers in (2, 3, 4, 5) else []
    if len(candidates) != 1:
        # Never leave a stale recipe selected after a different rack was scanned.
        PlcVisionDefaults.objects.update_or_create(pk=1, defaults={field: None})
        if len(candidates) > 1:
            raise ValueError(f'{layers}层存在多个已启用的3D配方，请只保留一个启用配方')
        raise ValueError(f'料框类型「{rack_type}」没有对应的已启用2/3/4/5层3D配方')
    recipe = candidates[0]
    PlcVisionDefaults.objects.update_or_create(pk=1, defaults={field: recipe})
    return recipe
