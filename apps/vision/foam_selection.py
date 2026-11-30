"""Shared recipe selection for continuous camera and offline video detection."""


def validate_color(value):
    if value not in ('gray', 'white'):
        raise ValueError('泡棉颜色只能为灰色或白色')
    return value


def current_selection():
    from .models import PlcVisionDefaults
    defaults = PlcVisionDefaults.objects.select_related('rack_recipe').filter(pk=1).first()
    recipe = defaults.rack_recipe if defaults else None
    if recipe is None:
        raise ValueError('未选择有效的默认视觉配方，请在配方管理页选择后再自动运行')
    if not recipe.enabled:
        raise ValueError('当前视觉配方已禁用，请选择已启用的视觉配方')
    return {'recipe_id': recipe.pk, 'recipe_name': recipe.recipe_name,
            'foam_color': validate_color(recipe.foam_color)}


def debug_selection(recipe_id):
    """Resolve an explicit debugging choice without changing automatic defaults."""
    if recipe_id in (None, ''):
        return current_selection()
    from .models import RackLocationRecipe
    if isinstance(recipe_id, bool) or not str(recipe_id).isdigit():
        raise ValueError('无效的调试配方编号')
    recipe = RackLocationRecipe.objects.filter(pk=int(recipe_id), enabled=True).first()
    if recipe is None:
        raise ValueError('调试配方不存在或已禁用，请重新选择')
    return {'recipe_id': recipe.pk, 'recipe_name': recipe.recipe_name,
            'foam_color': validate_color(recipe.foam_color)}
