"""Global rack rivet detector controls, shared by UI and computation."""
from django import forms

MATCH_DEFAULTS = dict(halcon_min_score=0.8, halcon_num_matches=0,
    halcon_angle_start=0., halcon_angle_extent=360.,
    halcon_scale_row_min=0.9, halcon_scale_row_max=1.1,
    halcon_scale_column_min=0.9, halcon_scale_column_max=1.1,
    halcon_max_overlap=0.5, halcon_greediness=0.75,
    halcon_subpixel='least_squares', halcon_pyramid_start=4, halcon_pyramid_end=1)

# Internal row assignment policy; retired UI options are never loaded from storage.
DEFAULTS = dict(require_both_rows=True, geometry_enabled=True,
    candidate_limit_enabled=True, candidate_limit=36,
    combination_limit_enabled=True, combination_limit=160,
    min_score_enabled=False, min_score=0.)
DEFAULTS.update(MATCH_DEFAULTS)
ROW_DEFAULTS = dict(row_line_tolerance_px=10.)
DEFAULTS.update(ROW_DEFAULTS)

class RivetSettingsForm(forms.Form):
    halcon_min_score = forms.FloatField(label='HALCON 最低匹配分数', min_value=0, max_value=1, help_text='默认 0.8。降低更容易检出，也可能增加误匹配。')
    halcon_angle_start = forms.FloatField(label='搜索起始角度（°）', min_value=0, max_value=360)
    halcon_angle_extent = forms.FloatField(label='搜索角度范围（°）', min_value=0.001, max_value=360, help_text='默认 360°；起始角度与范围之和不能超过当前模板的 360°。')
    halcon_scale_row_min = forms.FloatField(label='行方向最小缩放', min_value=0.9, max_value=1.1)
    halcon_scale_row_max = forms.FloatField(label='行方向最大缩放', min_value=0.9, max_value=1.1)
    halcon_scale_column_min = forms.FloatField(label='列方向最小缩放', min_value=0.9, max_value=1.1)
    halcon_scale_column_max = forms.FloatField(label='列方向最大缩放', min_value=0.9, max_value=1.1, help_text='当前模板建模范围为 0.9–1.1，可在范围内收紧；扩大需重新建模。')
    halcon_max_overlap = forms.FloatField(label='最大重叠比例', min_value=0, max_value=1)
    halcon_greediness = forms.FloatField(label='搜索贪婪度', min_value=0, max_value=1, help_text='默认 0.75；较高通常更快，但可能漏检。')
    halcon_subpixel = forms.ChoiceField(label='亚像素精度', choices=[('least_squares', '最小二乘（默认）'), ('interpolation', '插值'), ('none', '不细化')])
    halcon_pyramid_start = forms.IntegerField(label='金字塔起始层', min_value=1, max_value=4)
    halcon_pyramid_end = forms.IntegerField(label='金字塔终止层', min_value=1, max_value=4, help_text='默认从第 4 层搜索至第 1 层；终止层不能大于起始层。')
    row_line_tolerance_px = forms.FloatField(label='铆钉排直线容差（基准像素）', min_value=0.1, max_value=100,
        help_text='默认 10 px（1440×1080 基准，随原图尺寸缩放）。三点/四点排中间圆心到两端连线的垂直距离不得超过此值；允许整排倾斜。只有一、两个点时无法验证共线性。')
    def clean(self):
        data = super().clean()
        for axis in ('row', 'column'):
            low, high = f'halcon_scale_{axis}_min', f'halcon_scale_{axis}_max'
            if low in data and high in data and data[low] > data[high]:
                self.add_error(high, '最大缩放不能小于最小缩放')
        if data.get('halcon_angle_start', 0) + data.get('halcon_angle_extent', 0) > 360:
            self.add_error('halcon_angle_extent', '起始角度与搜索范围之和不能超过 360°')
        if data.get('halcon_pyramid_end', 1) > data.get('halcon_pyramid_start', 4):
            self.add_error('halcon_pyramid_end', '终止层不能大于起始层')
        return data


def load_settings():
    from .models import PlcVisionDefaults
    saved = PlcVisionDefaults.objects.filter(pk=1).values_list('rivet_2d_settings', flat=True).first()
    return {key: (saved or {}).get(key, value) for key, value in dict(MATCH_DEFAULTS, **ROW_DEFAULTS).items() if key != 'halcon_num_matches'}
