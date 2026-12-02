"""Validate actual template data, never infer readiness from recipe names."""
def validate_automatic_recipe(recipe):
    from .rack_rivet import recipe_summary
    from .rack_robot_points import workspace_context, robot_point_difference
    if not recipe.enabled:
        raise ValueError('默认视觉配方已禁用')
    summary = recipe_summary(recipe)
    if not summary['ready']:
        raise ValueError('默认3D配方不可用于自动定位：' + '；'.join(summary['issues']))
    if not 1 <= recipe.layer_no <= recipe.layer_count:
        raise ValueError('检测层号超出配方层数')
    reference = recipe.roi_config['cloud_center_reference']
    robot_point_difference(reference['measurement'], reference, workspace_context(recipe))
