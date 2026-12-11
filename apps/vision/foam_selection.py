"""Shared recipe selection for continuous camera and offline video detection."""


FOAM_DURATION_MIN_SECONDS = 1
FOAM_DURATION_MAX_SECONDS = 10
FOAM_DURATION_CHOICES = tuple(range(FOAM_DURATION_MIN_SECONDS, FOAM_DURATION_MAX_SECONDS + 1))
DEFAULT_FOAM_DURATION_SECONDS = 5


def validate_algorithm(value):
    if value not in ('rack_2_3', 'rack_4', 'rack_5'):
        raise ValueError('泡棉算法只能选择二/三层料架、四层料架或五层料架')
    return value


def validate_color(value):
    if value not in ('gray', 'white'):
        raise ValueError('泡棉颜色只能为灰色或白色')
    return value


def validate_duration_seconds(value):
    if isinstance(value, str):
        value = value.strip()
        if value in tuple(str(second) for second in FOAM_DURATION_CHOICES):
            return int(value)
        raise ValueError('检测时间只能为 1 至 10 秒的整数')
    if type(value) is int and value in FOAM_DURATION_CHOICES:
        return value
    raise ValueError('检测时间只能为 1 至 10 秒的整数')


def current_selection():
    from .models import PlcVisionDefaults
    from .plc_defaults import resolve_default_recipe
    from .recipe_paths import effective_video_2d_dir_raw
    defaults = PlcVisionDefaults.objects.select_related('rack_recipe', 'rack_recipe_2').filter(pk=1).first()
    recipe = resolve_default_recipe(defaults)
    return {'rack_slot': defaults.active_rack_slot, 'recipe_id': recipe.pk, 'recipe_name': recipe.recipe_name,
            'foam_color': validate_color(recipe.foam_color),
            'foam_algorithm': validate_algorithm(recipe.foam_algorithm),
            'foam_duration_seconds': validate_duration_seconds(recipe.foam_duration_seconds),
            'video_2d_dir': effective_video_2d_dir_raw(recipe)}


def debug_selection(recipe_id):
    """Resolve an explicit debugging choice without changing automatic defaults."""
    if recipe_id in (None, ''):
        return current_selection()
    from .models import RackLocationRecipe
    from .recipe_paths import effective_video_2d_dir_raw
    if isinstance(recipe_id, bool) or not str(recipe_id).isdigit():
        raise ValueError('无效的调试配方编号')
    recipe = RackLocationRecipe.objects.filter(pk=int(recipe_id), enabled=True).first()
    if recipe is None:
        raise ValueError('调试配方不存在或已禁用，请重新选择')
    return {'recipe_id': recipe.pk, 'recipe_name': recipe.recipe_name,
            'foam_color': validate_color(recipe.foam_color),
            'foam_algorithm': validate_algorithm(recipe.foam_algorithm),
            'foam_duration_seconds': validate_duration_seconds(recipe.foam_duration_seconds),
            'video_2d_dir': effective_video_2d_dir_raw(recipe)}
