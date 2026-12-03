"""Global rack rivet detector controls, shared by UI and computation."""
from django import forms

DEFAULTS = dict(radius_enabled=True, min_radius=10, max_radius=21,
    distance_enabled=True, min_distance=22, custom_hough=False, edge_threshold=70,
    circle_threshold=18, require_both_rows=True, brightness_enabled=True,
    brightness_delta=8, brightness_cap=100, geometry_enabled=True,
    candidate_limit_enabled=True, candidate_limit=36,
    combination_limit_enabled=True, combination_limit=160,
    min_score_enabled=False, min_score=0.)

class RivetSettingsForm(forms.Form):
    radius_enabled = forms.BooleanField(label='启用半径范围', required=False, help_text='关闭后在整幅图像范围搜索圆半径，计算可能变慢。')
    min_radius = forms.IntegerField(label='最小半径（基准像素）', min_value=1, max_value=2000)
    max_radius = forms.IntegerField(label='最大半径（基准像素）', min_value=2, max_value=2000)
    distance_enabled = forms.BooleanField(label='启用圆心最小间距', required=False, help_text='关闭后仅保留检测器必需的 1 像素间距。')
    min_distance = forms.IntegerField(label='圆心最小间距（基准像素）', min_value=1, max_value=2000)
    custom_hough = forms.BooleanField(label='启用自定义找圆阈值', required=False, help_text='关闭时使用边缘 70、找圆 18；底层找圆不能不使用阈值。')
    edge_threshold = forms.IntegerField(label='边缘阈值', min_value=1, max_value=1000)
    circle_threshold = forms.IntegerField(label='找圆阈值', min_value=1, max_value=1000)
    require_both_rows = forms.BooleanField(label='要求上下两排齐全', required=False, help_text='关闭后只选当前配方的目标排；另一排缺失时，上下排身份更容易误选。每排数量始终等于层数减一。')
    brightness_enabled = forms.BooleanField(label='启用亮度评分', required=False)
    brightness_delta = forms.IntegerField(label='圆周亮度差', min_value=0, max_value=255)
    brightness_cap = forms.IntegerField(label='对比度评分上限', min_value=1, max_value=255)
    geometry_enabled = forms.BooleanField(label='启用共线与间距均匀评分', required=False, help_text='仅影响排序，不作固定像素淘汰。')
    candidate_limit_enabled = forms.BooleanField(label='启用候选数量截断', required=False)
    candidate_limit = forms.IntegerField(label='最多参与组合的圆', min_value=6, max_value=500)
    combination_limit_enabled = forms.BooleanField(label='启用组合数量截断', required=False)
    combination_limit = forms.IntegerField(label='最多参与配对的行组合', min_value=2, max_value=2000)
    min_score_enabled = forms.BooleanField(label='启用最低平均排列评分', required=False, help_text='关闭时直接选最优排列；开启后低于设定值则不输出识别结果。该分数不是概率。')
    min_score = forms.FloatField(label='最低平均排列评分', min_value=-100, max_value=100)

    def clean(self):
        data = super().clean()
        if data.get('radius_enabled') and data.get('min_radius', 0) >= data.get('max_radius', 2001):
            self.add_error('max_radius', '最大半径必须大于最小半径')
        return data


def load_settings():
    from .models import PlcVisionDefaults
    saved = PlcVisionDefaults.objects.filter(pk=1).values_list('rivet_2d_settings', flat=True).first()
    return dict(DEFAULTS, **(saved or {}))
