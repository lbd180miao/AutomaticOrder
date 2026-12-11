from django.db import models

from apps.core.constants import RackSide, ResultStatus, VisionImageType, VisionTaskType
from apps.core.models import TimeStampedModel

# 导入手眼标定模型
from .models_hand_eye import (
    HandEyeCalibration,
    HandEyeCalibrationSample,
    HandEyeVerificationResult,
)

# 导入3D ROI模型
from .models_3d_roi import (
    RackLocationROI3DEnhanced,
    ROI3DTemplate,
    ROI3DType,
    ROI3DCoordinateSystem,
)


class VisionTask(TimeStampedModel):
    plc_status = models.CharField(max_length=24, blank=True)
    plc_error = models.TextField(blank=True)
    plc_finished_at = models.DateTimeField(null=True, blank=True)

    job_id = models.CharField(max_length=64, blank=True, db_index=True)
    stage = models.CharField(max_length=32, blank=True)
    stage_started_at = models.DateTimeField(null=True, blank=True)
    deadline_at = models.DateTimeField(null=True, blank=True)

    is_production = models.BooleanField(default=False)
    task_type = models.CharField(max_length=64, choices=VisionTaskType.choices)
    product = models.ForeignKey('production.Product', null=True, blank=True, on_delete=models.SET_NULL)
    rack = models.ForeignKey('production.Rack', null=True, blank=True, on_delete=models.SET_NULL)
    status = models.CharField(max_length=32, choices=ResultStatus.choices, default=ResultStatus.PENDING)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True)

    @property
    def stage_label(self):
        return {'QUEUED': '等待处理', 'CAPTURING': '相机采集', 'CALCULATING': '计算与保存',
                'COMPLETED': '处理完成', 'INTERRUPTED': '任务中断'}.get(self.stage, self.stage)

    def __str__(self):
        return f'{self.task_type}:{self.status}'


class VisionArchiveJob(TimeStampedModel):
    task = models.OneToOneField(VisionTask, on_delete=models.CASCADE, related_name='archive_job')
    status = models.CharField(max_length=16, default='WAITING', db_index=True)
    payload = models.JSONField(default=dict)
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True)
    package_path = models.TextField(blank=True)
    elapsed_ms = models.FloatField(null=True, blank=True)

    @property
    def status_label(self):
        return {'WAITING': '等待检测结果', 'PENDING': '等待归档', 'RUNNING': '正在归档',
                'DONE': '归档完成', 'FAILED': '归档失败，待重试'}.get(self.status, self.status)


class RackLocationRecipe(TimeStampedModel):
    """统一视觉配方：3D 料架定位及 2D 视频流泡棉算法、颜色与检测时间。

    不复用已停用的单张图片检测 VisionRecipe。
    一条记录对应一套完整料架配方；position_no 和 layer_no 仅保留给旧定位链路兼容。
    """

    recipe_name = models.CharField(max_length=128, unique=True)
    foam_algorithm = models.CharField('2D 泡棉算法', max_length=16, default='rack_2_3',
        choices=(
            ('rack_2_3', '二/三层料架（仅检查左右有无泡棉）'),
            ('rack_4', '四层料架（仅检查左右有无泡棉）'),
            ('rack_5', '五层料架（仅检查左右有无泡棉）'),
        ))
    foam_color = models.CharField('泡棉颜色', max_length=8, default='gray',
                                  choices=(('gray', '灰色'), ('white', '白色')))
    foam_duration_seconds = models.PositiveSmallIntegerField(
        '2D 泡棉检测时间（秒）',
        default=5,
        choices=tuple((second, f'{second} 秒') for second in range(1, 11)),
    )
    log_dir = models.CharField('日志保存路径', max_length=512, default='D:/上位机视觉记录/logs',
                               help_text='全局日志保存目录；修改后同步所有配方并全局生效。')
    history_3d_dir = models.CharField(
        '3D 历史记录路径',
        max_length=512,
        default='D:/上位机视觉记录/3D',
        help_text='3D 定位历史数据包保存目录；支持绝对路径或相对数据目录的路径。',
    )
    video_2d_dir = models.CharField(
        '2D 视频保存路径',
        max_length=512,
        default='D:/上位机视觉记录/2D',
        help_text='2D 泡棉触发录像保存目录；支持绝对路径或相对数据目录的路径。',
    )
    rack_type = models.CharField(max_length=64, blank=True)
    rack_side = models.CharField(
        max_length=16,
        choices=RackSide.choices,
        default=RackSide.BOTH,
        help_text='保留兼容字段；现场不区分左右时使用 BOTH。',
    )
    position_no = models.PositiveIntegerField(default=1, db_index=True)
    layer_count = models.PositiveIntegerField(default=3)
    layer_no = models.PositiveIntegerField(default=1, db_index=True)
    camera_device = models.ForeignKey(
        'devices.Device',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='rack_location_recipes',
    )
    camera_config = models.ForeignKey(
        'dm_camera.DMCameraConfig',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='rack_location_recipes',
    )
    capture_pose_name = models.CharField(max_length=128, blank=True)
    CAPTURE_POSE_SLOT_CHOICES = (
        (1, '料框1（左边料架）'),
        (2, '料框2（右边料架）'),
    )
    capture_pose_slot = models.PositiveSmallIntegerField(
        '机器人拍照位姿',
        default=1,
        choices=CAPTURE_POSE_SLOT_CHOICES,
        help_text='选择该配方使用的手眼标定机器人拍照位姿：1=料框1（左边料架），2=料框2（右边料架）',
    )
    
    # 手眼标定配置（外键关联）
    hand_eye_calibration = models.ForeignKey(
        'vision.HandEyeCalibration',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='rack_location_recipes',
        help_text='关联的手眼标定配置，用于坐标转换'
    )
    
    # 标准位姿（理论值）- 用于计算补偿
    standard_x = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    standard_y = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    standard_z = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    standard_rz = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    
    # 机器人拍照位姿（T_base_flange）- 用于坐标转换
    capture_pose = models.JSONField(
        default=dict, 
        blank=True,
        help_text='机器人拍照位姿 {"x": 0, "y": 0, "z": 0, "rx": 0, "ry": 0, "rz": 0}'
    )
    
    roi_config = models.JSONField(default=dict, blank=True)
    reference_feature_config = models.JSONField(default=dict, blank=True)
    positioning_config = models.JSONField(
        default=dict, blank=True,
        help_text='rack_3d 定位参数；长度 mm，密度 points/mm³，角度 °。空对象使用默认值。',
    )
    
    # 保留旧字段用于向后兼容
    hand_eye_config = models.JSONField(
        default=dict, 
        blank=True,
        help_text='已废弃，请使用hand_eye_calibration外键'
    )
    
    max_offset_x = models.DecimalField(max_digits=10, decimal_places=3, default=10)
    max_offset_y = models.DecimalField(max_digits=10, decimal_places=3, default=10)
    max_offset_z = models.DecimalField(max_digits=10, decimal_places=3, default=10)
    max_offset_rz = models.DecimalField(max_digits=10, decimal_places=3, default=5)
    confidence_threshold = models.DecimalField(max_digits=5, decimal_places=4, default=0.7000)
    enabled = models.BooleanField(default=True)

    # ------------------------------------------------------------------
    # V2 刚体变换补偿：局部三维几何模板（向下兼容，不删除任何旧字段）
    # ------------------------------------------------------------------
    local_template_std = models.JSONField(
        null=True,
        blank=True,
        verbose_name="标准局部3D模板",
        help_text="示教阶段建立的标准局部坐标系模板，包含 T_std(4x4)、三平面参数等。"
                  "由 RigidBodyCompensationAlgorithm.teach_mode_build_template() 生成并序列化存储。"
    )
    local_template_built_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="标准模板建立时间",
    )
    local_template_version = models.CharField(
        max_length=32,
        default="v2_rigid_body",
        verbose_name="模板算法版本",
        help_text="用于未来算法升级时的版本兼容判断",
    )
    roi_weights = models.JSONField(
        default=dict,
        blank=True,
        verbose_name="区域权重配置",
        help_text='{"w1": 0.5, "w3": 0.5}，控制区域1和区域3在Z轴加权平均中的权重',
    )


    class Meta:
        ordering = ['rack_type', 'recipe_name', '-updated_at']
        indexes = [
            models.Index(fields=['position_no', 'layer_no', 'enabled']),
        ]

    def __str__(self):
        rack_no = self.rack_type or '未设置料架号'
        return f'{self.recipe_name}（{self.layer_count}层料架，{rack_no}）'

    def clean(self):
        from django.core.exceptions import ValidationError
        from .recipe_paths import validate_history_3d_dir, validate_video_2d_dir

        super().clean()
        errors = {}
        for field_name, validator in (
            ('history_3d_dir', validate_history_3d_dir),
            ('video_2d_dir', validate_video_2d_dir),
        ):
            try:
                setattr(self, field_name, validator(getattr(self, field_name)))
            except ValueError as exc:
                errors[field_name] = str(exc)
        if errors:
            raise ValidationError(errors)

    def applies_to(self, *, position_no, layer_no):
        return (
            self.enabled
            and int(self.position_no) == int(position_no)
            and int(self.layer_no) == int(layer_no)
        )


class RackLocationROI3D(TimeStampedModel):
    MODE_GLOBAL = 'global'
    MODE_LOCAL = 'local'
    MODE_CHOICES = (
        (MODE_GLOBAL, '全局定位'),
        (MODE_LOCAL, '局部定位'),
    )

    recipe = models.ForeignKey(
        RackLocationRecipe,
        on_delete=models.CASCADE,
        related_name='rois_3d',
    )
    roi_name = models.CharField(max_length=128)
    mode = models.CharField(max_length=16, choices=MODE_CHOICES)
    layer_no = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    coordinate_system = models.CharField(max_length=32, default='rack')
    x_min = models.DecimalField(max_digits=10, decimal_places=3)
    x_max = models.DecimalField(max_digits=10, decimal_places=3)
    y_min = models.DecimalField(max_digits=10, decimal_places=3)
    y_max = models.DecimalField(max_digits=10, decimal_places=3)
    z_min = models.DecimalField(max_digits=10, decimal_places=3)
    z_max = models.DecimalField(max_digits=10, decimal_places=3)
    enabled = models.BooleanField(default=True)

    class Meta:
        ordering = ['recipe_id', 'mode', 'layer_no', '-updated_at']
        indexes = [
            models.Index(fields=['recipe', 'mode', 'layer_no', 'enabled']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['recipe'],
                condition=models.Q(mode='global', enabled=True),
                name='unique_enabled_global_3d_roi_per_recipe',
            ),
            models.UniqueConstraint(
                fields=['recipe', 'layer_no'],
                condition=models.Q(mode='local', enabled=True),
                name='unique_enabled_local_3d_roi_per_recipe_layer',
            ),
            models.CheckConstraint(
                condition=models.Q(x_min__lt=models.F('x_max')),
                name='rack_3d_roi_x_min_lt_x_max',
            ),
            models.CheckConstraint(
                condition=models.Q(y_min__lt=models.F('y_max')),
                name='rack_3d_roi_y_min_lt_y_max',
            ),
            models.CheckConstraint(
                condition=models.Q(z_min__lt=models.F('z_max')),
                name='rack_3d_roi_z_min_lt_z_max',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.mode == self.MODE_GLOBAL:
            self.layer_no = None
        elif self.mode == self.MODE_LOCAL and self.layer_no is None:
            errors['layer_no'] = 'local ROI requires layer_no'

        if self.x_min is not None and self.x_max is not None and self.x_min >= self.x_max:
            errors['x_min'] = 'x_min must be less than x_max'
        if self.y_min is not None and self.y_max is not None and self.y_min >= self.y_max:
            errors['y_min'] = 'y_min must be less than y_max'
        if self.z_min is not None and self.z_max is not None and self.z_min >= self.z_max:
            errors['z_min'] = 'z_min must be less than z_max'
        if errors:
            from django.core.exceptions import ValidationError
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        layer = f'L{self.layer_no}' if self.layer_no else 'GLOBAL'
        return f'{self.recipe.recipe_name}:{self.mode}:{layer}:{self.roi_name}'


class RackLocationResult(TimeStampedModel):
    vision_task = models.ForeignKey(VisionTask, on_delete=models.CASCADE, related_name='rack_results')
    recipe = models.ForeignKey(
        RackLocationRecipe,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='results',
    )
    rack = models.ForeignKey('production.Rack', null=True, blank=True, on_delete=models.SET_NULL)
    side = models.CharField(max_length=16, choices=RackSide.choices)
    position_no = models.PositiveIntegerField(default=1, db_index=True)
    layer_no = models.PositiveIntegerField(default=1, db_index=True)
    offset_x = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    offset_y = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    offset_z = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    offset_rz = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    actual_x = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    actual_y = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    actual_z = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    confidence = models.DecimalField(max_digits=5, decimal_places=4, default=0)
    measured_layer_height = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    measured_layer_spacing = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    recipe_layer_height = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    recipe_layer_spacing = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    is_recipe_matched = models.BooleanField(default=False)
    is_success = models.BooleanField(default=False)
    error_code = models.CharField(max_length=64, blank=True)
    error_message = models.TextField(blank=True)
    raw_data_path = models.CharField(max_length=512, blank=True)
    result_image_path = models.CharField(max_length=512, blank=True)
    roi_data = models.JSONField(
        default=dict,
        blank=True,
        help_text='本次定位使用的ROI快照（像素ROI与三维坐标范围）',
    )
    plc_write_status = models.CharField(max_length=32, default='SKIPPED')
    plc_error_message = models.TextField(blank=True)
    result_data = models.JSONField(default=dict, blank=True)


class FoamInspectionResult(TimeStampedModel):
    vision_task = models.ForeignKey(VisionTask, on_delete=models.CASCADE, related_name='foam_results')
    product = models.ForeignKey('production.Product', null=True, blank=True, on_delete=models.SET_NULL)
    rack = models.ForeignKey('production.Rack', null=True, blank=True, on_delete=models.SET_NULL)
    position_index = models.PositiveIntegerField(default=0)
    is_present = models.BooleanField(default=False)
    is_aligned = models.BooleanField(default=False)
    has_lifted_edge = models.BooleanField(default=False)
    score = models.DecimalField(max_digits=6, decimal_places=3, default=0)
    is_passed = models.BooleanField(default=False)
    
    # 详细检测数据字段
    offset_x_px = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text='X轴偏移（像素）')
    offset_y_px = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text='Y轴偏移（像素）')
    offset_x_mm = models.DecimalField(max_digits=10, decimal_places=3, default=0, help_text='X轴偏移（毫米，由 mm_per_pixel 标定系数换算）')
    offset_y_mm = models.DecimalField(max_digits=10, decimal_places=3, default=0, help_text='Y轴偏移（毫米，由 mm_per_pixel 标定系数换算）')
    coverage_ratio = models.DecimalField(max_digits=5, decimal_places=4, default=0, help_text='泡棉覆盖率')
    defect_type = models.CharField(max_length=32, default='NONE', help_text='缺陷类型')
    
    result_data = models.JSONField(default=dict, blank=True)


    @property
    def failure_reason(self):
        if self.is_passed:
            return ''
        labels = {
            'roi_too_small': '检测区域太小', 'no_dark_support': '未找到暗色支撑区域',
            'mask_saturated': '分割掩膜饱和', 'product_registration_failed': '产品定位失败',
            'no_foam_detected': '未检出泡棉', 'coverage_below_threshold': '覆盖率低于阈值',
            'area_below_minimum': '面积低于下限', 'area_above_maximum': '面积超过上限',
            'incomplete': '形状缺损', 'excess_area': '超出标准区域',
            'local_defect': '局部缺损', 'misaligned': '位置偏移',
        }
        details = []
        snapshot = self.result_data or {}
        for side, measurement in (snapshot.get('sides') or {}).items():
            codes = list(measurement.get('quality_failures') or [])
            if measurement.get('reason'):
                codes.append(measurement['reason'])
            if codes:
                side_name = {'left': '左侧', 'right': '右侧'}.get(side, side)
                details.append(side_name + '：' + '、'.join(labels.get(c, c) for c in dict.fromkeys(codes)))
        registration = snapshot.get('product_registration') or {}
        if registration.get('reason'):
            details.append(str(registration['reason']))
        if not details:
            details.append({'MISSING': '泡棉缺失或覆盖不足', 'MISALIGNED': '泡棉位置偏移'}.get(
                self.defect_type, f'检测判定不合格（{self.defect_type}）'))
        details.append(f'覆盖率 {self.coverage_ratio:.1%}，X 偏移 {self.offset_x_px:+.1f} px，Y 偏移 {self.offset_y_px:+.1f} px')
        return '；'.join(details)


class VisionImage(TimeStampedModel):
    vision_task = models.ForeignKey(VisionTask, on_delete=models.CASCADE, related_name='images')
    image_type = models.CharField(max_length=32, choices=VisionImageType.choices)
    file = models.FileField(upload_to='vision/%Y/%m/%d/')
    width = models.PositiveIntegerField(default=0)
    height = models.PositiveIntegerField(default=0)
    captured_at = models.DateTimeField(null=True, blank=True)


class CalibrationProfile(TimeStampedModel):
    name = models.CharField(max_length=128)
    device_code = models.CharField(max_length=64)
    version = models.CharField(max_length=32)
    transform_data = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True)


class FoamRackSpec(TimeStampedModel):
    """Level-1 classification for 2D foam recipes."""

    name = models.CharField('规格名称', max_length=128)
    rack_type = models.CharField(
        '料架类型码',
        max_length=64,
        unique=True,
        help_text='与 VisionRecipe.rack_type 保持一致',
    )
    layer_count = models.PositiveIntegerField('料架层数', default=3)
    remark = models.TextField('备注', blank=True)
    is_active = models.BooleanField('启用', default=True, db_index=True)

    class Meta:
        ordering = ['layer_count', 'name']
        verbose_name = '2D泡棉料架规格'

    def __str__(self):
        return f'{self.name}（{self.layer_count} 层）'


class FoamProductLayout(TimeStampedModel):
    """Level-2 product capacity profile under one foam rack specification."""

    rack_spec = models.ForeignKey(
        FoamRackSpec,
        on_delete=models.CASCADE,
        related_name='product_layouts',
        verbose_name='料架规格',
    )
    product_code = models.CharField('产品码', max_length=128)
    product_name = models.CharField('产品名称', max_length=128, blank=True)
    qty_per_layer = models.PositiveIntegerField('每层产品数', default=5)
    is_active = models.BooleanField('启用', default=True, db_index=True)

    class Meta:
        ordering = ['rack_spec', 'product_code']
        verbose_name = '2D泡棉产品布局'
        unique_together = [('rack_spec', 'product_code')]

    @property
    def total_positions(self):
        return self.rack_spec.layer_count * self.qty_per_layer

    def __str__(self):
        return f'{self.product_name or self.product_code} / {self.rack_spec.name}'


class VisionRecipe(TimeStampedModel):
    RECIPE_TYPE_CHOICES = (
        ('FOAM_2D', '泡棉检测配方'),
        ('RACK_3D', '料架定位配方'),
    )

    recipe_type = models.CharField(max_length=32, choices=RECIPE_TYPE_CHOICES)
    name = models.CharField(max_length=100)
    foam_product_layout = models.ForeignKey(
        FoamProductLayout,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='recipes',
        verbose_name='2D泡棉产品布局',
    )
    product_code = models.CharField(max_length=100, blank=True, null=True)
    rack_type = models.CharField(max_length=100, blank=True, null=True)
    camera_side = models.CharField(max_length=20, blank=True, null=True, default='both')
    pos = models.IntegerField(default=0)
    image_width = models.IntegerField(default=1280)
    image_height = models.IntegerField(default=720)
    roi_config = models.JSONField(default=dict, blank=True)
    threshold_config = models.JSONField(default=dict, blank=True)
    algorithm_config = models.JSONField(default=dict, blank=True)
    standard_template_config = models.JSONField(
        default=dict,
        blank=True,
        help_text='2D泡棉标准模板快照，包含左右掩膜、ROI、分辨率和特征摘要',
    )
    standard_template_built_at = models.DateTimeField(null=True, blank=True)
    standard_template_version = models.CharField(max_length=64, blank=True, default='')
    is_active = models.BooleanField(default=True)
    remark = models.TextField(blank=True, null=True)

    class Meta:
        ordering = ['recipe_type', 'pos', '-updated_at']

    def __str__(self):
        return f'{self.name}({self.recipe_type}, POS {self.pos})'


class FactoryRecipe(TimeStampedModel):
    name = models.CharField('工厂配方名称', max_length=128, unique=True)
    rack_recipe = models.ForeignKey(RackLocationRecipe, verbose_name='3D 配方',
                                    null=True, blank=True, on_delete=models.SET_NULL)
    foam_recipe = models.ForeignKey(VisionRecipe, verbose_name='2D 配方', on_delete=models.PROTECT,
                                   limit_choices_to={'recipe_type': 'FOAM_2D'})
    plc_mapping = models.ForeignKey('mes.PkgTypeMapping', verbose_name='PLC 映射', on_delete=models.PROTECT)


class PlcVisionDefaults(TimeStampedModel):
    """The singleton selection used by PLC automatic vision requests."""

    rivet_2d_settings = models.JSONField('料架二维识别设置', default=dict, blank=True)

    foam_recipe = models.ForeignKey(VisionRecipe, null=True, blank=True,
                                    on_delete=models.SET_NULL)
    rack_recipe = models.ForeignKey(RackLocationRecipe, null=True, blank=True,
                                    on_delete=models.SET_NULL)

    rack_recipe_2 = models.ForeignKey(RackLocationRecipe, null=True, blank=True,
                                      on_delete=models.SET_NULL, related_name='plc_defaults_slot_2')
    active_rack_slot = models.PositiveSmallIntegerField(default=1, null=True, blank=True)
    log_dir = models.CharField('日志保存路径', max_length=512, default='D:/上位机视觉记录/logs',
                               help_text='全局日志保存目录；修改后同步所有配方并全局生效。')
    history_3d_dir = models.CharField(
        '全局 3D 历史记录路径',
        max_length=512,
        default='D:/上位机视觉记录/3D',
        help_text='全局 3D 定位历史数据包保存目录；修改后同步所有配方并全局生效。',
    )
    video_2d_dir = models.CharField(
        '全局 2D 视频保存路径',
        max_length=512,
        default='D:/上位机视觉记录/2D',
        help_text='全局 2D 泡棉触发录像保存目录；修改后同步所有配方并全局生效。',
    )
    known_history_3d_dirs = models.JSONField('曾用 3D 历史记录路径', default=list, blank=True)
    known_video_2d_dirs = models.JSONField('曾用 2D 视频保存路径', default=list, blank=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(pk=1),
                                              name='plc_vision_defaults_singleton')]


class RackMeasurementProfile(TimeStampedModel):
    """2D 料架层高/层距测量参数，供手动调试和 PLC 自动流程共用。"""

    name = models.CharField(max_length=128, default='默认料架测量配置')
    camera_code = models.CharField(max_length=64, default='CAM-INSPECT-RACK-01')
    roi_x = models.PositiveIntegerField(default=0)
    roi_y = models.PositiveIntegerField(default=0)
    roi_width = models.PositiveIntegerField(default=0, help_text='0 表示延伸到图像右边界')
    roi_height = models.PositiveIntegerField(default=0, help_text='0 表示延伸到图像下边界')
    mm_per_pixel = models.DecimalField(max_digits=10, decimal_places=6, default=1)
    edge_threshold = models.DecimalField(max_digits=5, decimal_places=4, default=0.18)
    min_peak_distance = models.PositiveIntegerField(default=8)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ['-is_active', '-updated_at']

    def __str__(self):
        return f'{self.name}:{self.camera_code}'


class RackLayerMeasurement(TimeStampedModel):
    """一次 2D 料架测量记录。手动调试不会推进工位状态机。"""

    SOURCE_CHOICES = (
        ('MANUAL_UPLOAD', '手动上传'),
        ('MANUAL_CAMERA', '手动拍照'),
        ('PLC_AUTO', 'PLC 自动触发'),
    )

    station_cycle = models.ForeignKey(
        'workflow.StationCycle', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='rack_measurements',
    )
    profile = models.ForeignKey(
        RackMeasurementProfile, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='measurements',
    )
    source = models.CharField(max_length=32, choices=SOURCE_CHOICES)
    input_image_path = models.CharField(max_length=512, blank=True)
    result_image_path = models.CharField(max_length=512, blank=True)
    detected_layer_count = models.PositiveIntegerField(default=0)
    measured_layer_height = models.DecimalField(
        max_digits=10, decimal_places=3, null=True, blank=True,
    )
    measured_layer_spacing = models.DecimalField(
        max_digits=10, decimal_places=3, null=True, blank=True,
    )
    confidence = models.DecimalField(max_digits=5, decimal_places=4, default=0)
    passed = models.BooleanField(null=True, blank=True)
    is_success = models.BooleanField(default=False)
    parameters = models.JSONField(default=dict, blank=True)
    result_data = models.JSONField(default=dict, blank=True)
    error_message = models.TextField(blank=True)

    class Meta:
        ordering = ['-created_at']
