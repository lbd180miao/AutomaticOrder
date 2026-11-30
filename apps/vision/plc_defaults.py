"""Persist explicit default choices independently of recipe copies and names."""
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_http_methods
import json
from django.db import transaction

from .models import PlcVisionDefaults, VisionRecipe, RackLocationRecipe


def get_default_recipe(kind):
    if kind != 'rack':
        raise ValueError('2D 配方已移除，连续检测不使用 PLC 配方')
    defaults = PlcVisionDefaults.objects.select_related('foam_recipe', 'rack_recipe').filter(pk=1).first()
    recipe = getattr(defaults, f'{kind}_recipe', None)
    valid = (recipe and recipe.is_active and recipe.recipe_type == 'FOAM_2D') if kind == 'foam' else (recipe and recipe.enabled)
    if not valid:
        label = '2D' if kind == 'foam' else '3D'
        raise ValueError(f'请在视觉配方管理页面选择已启用的 {label} 默认配方')
    return recipe


@require_http_methods(['GET', 'POST'])
def api_plc_defaults(request):
    if request.method == 'POST':
        try:
            data = json.loads(request.body or '{}')
            kind = data.get('kind')
            if kind != 'rack':
                raise ValueError('未知配方类型')
            if 'recipe_id' not in data:
                raise ValueError('缺少 recipe_id；清空默认配方请显式传 null')
            raw_id = data.get('recipe_id')
            recipe = None
            if raw_id is not None:
                if isinstance(raw_id, bool) or not str(raw_id).isdigit() or not 0 < int(raw_id) <= 9223372036854775807:
                    raise ValueError('配方编号必须为正整数；清空默认配方请传 null')
                recipe = RackLocationRecipe.objects.filter(pk=int(raw_id), enabled=True).first()
                if recipe is None:
                    return JsonResponse({'success': False, 'error': '配方不存在或已禁用，请重新选择'}, status=404)
            PlcVisionDefaults.objects.update_or_create(pk=1, defaults={f'{kind}_recipe': recipe})
            if recipe is not None:
                from .foam_live import retry_automatic_after_recipe_change
                transaction.on_commit(retry_automatic_after_recipe_change)
        except (ValueError, TypeError, AttributeError) as exc:
            return JsonResponse({'success': False, 'error': str(exc)}, status=400)
    defaults = PlcVisionDefaults.objects.filter(pk=1).first()
    return JsonResponse({'success': True,
                         'rack_recipe_id': defaults.rack_recipe_id if defaults else None})
