"""Validate configuration and calibration for template-free robot coordinates."""
def validate_automatic_recipe(recipe, rack_slot=None):
    from .rack_rivet import recipe_summary
    if not recipe.enabled:
        raise ValueError('自动匹配配方已禁用')
    summary = recipe_summary(recipe, rack_slot=rack_slot)
    if not summary['ready']:
        raise ValueError('自动匹配的3D配方不可用于自动定位：' + '；'.join(summary['issues']))
    if not 1 <= recipe.layer_no <= recipe.layer_count:
        raise ValueError('检测层号超出配方层数')
