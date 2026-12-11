from django.db import models
from django.core.validators import MinValueValidator, MaxValueValidator

from apps.core.constants import MesAction
from apps.core.models import TimeStampedModel


class PkgTypeMapping(TimeStampedModel):
    class RackType(models.TextChoices):
        TWO = '两层', '两层'
        THREE = '三层', '三层'
        FOUR = '四层', '四层'
        FIVE = '五层', '五层'

    pkg_type_code = models.CharField('PkgTypeCode', max_length=128, unique=True)
    rack_type = models.CharField('标准料架类型', max_length=16)
    plc_value = models.SmallIntegerField('PLC 写入值', null=True, blank=True,
        validators=[MinValueValidator(-32768), MaxValueValidator(32767)])
    enabled = models.BooleanField('启用', default=True)

    class Meta:
        verbose_name = 'MES 包装编码映射'
        verbose_name_plural = verbose_name
        ordering = ['pkg_type_code']


    def __str__(self):
        return f'{self.pkg_type_code} → {self.rack_type}'


class MesRecord(TimeStampedModel):
    action = models.CharField(max_length=64, choices=MesAction.choices)
    product = models.ForeignKey('production.Product', null=True, blank=True, on_delete=models.SET_NULL)
    rack = models.ForeignKey('production.Rack', null=True, blank=True, on_delete=models.SET_NULL)
    request_payload = models.JSONField(default=dict, blank=True)
    response_payload = models.JSONField(default=dict, blank=True)
    success = models.BooleanField(default=False)
    error_message = models.TextField(blank=True)

    def __str__(self):
        return f'{self.action}:{self.success}'


class LocalBinding(TimeStampedModel):
    """Local rack-to-product binding ledger supporting seal validation and manual sealing."""

    class SealStatus(models.TextChoices):
        UNSEALED = 'UNSEALED', '未封箱'
        OK = 'OK', 'OK'
        NG = 'NG', 'NG'

    rack_code = models.CharField(max_length=64, blank=True, default='', db_index=True)
    rack_round = models.CharField(max_length=128, blank=True, default='', db_index=True)
    product_codes = models.JSONField(default=list, blank=True)
    bound_product_codes = models.JSONField(default=list, blank=True)
    manual_product_codes = models.JSONField(default=list, blank=True)
    failed_product_codes = models.JSONField(default=list, blank=True)
    bin_code = models.CharField(max_length=128, blank=True)
    expected_quantity = models.PositiveIntegerField(default=0)
    mes_hu_qty = models.PositiveIntegerField(null=True, blank=True)
    mes_part_no = models.CharField(max_length=128, blank=True, default='')
    mes_pkg_type_code = models.CharField(max_length=128, blank=True, default='')
    mes_hu_max_qty = models.PositiveIntegerField(null=True, blank=True)
    seal_status = models.CharField(
        max_length=16,
        choices=SealStatus.choices,
        default=SealStatus.UNSEALED,
        db_index=True,
    )
    seal_error = models.TextField(blank=True, default='')

    @property
    def is_sealed_ok(self) -> bool:
        return self.seal_status == self.SealStatus.OK

    @property
    def bound_set(self) -> set:
        return set(self.bound_product_codes or [])

    @property
    def pending_product_codes(self) -> list:
        bound = self.bound_set
        return [code for code in (self.product_codes or []) if code not in bound]

    @property
    def product_items(self) -> list:
        bound = self.bound_set
        manual = set(self.manual_product_codes or [])
        failed = set(self.failed_product_codes or [])
        items = []
        for code in self.product_codes or []:
            state = ('bound' if code in bound else 'manual-failed' if code in manual and code in failed
                     else 'manual' if code in manual else 'failed')
            label = {'bound': '已绑', 'manual-failed': '新增绑定失败', 'manual': '新增待绑', 'failed': '未绑定·人工处理'}[state]
            items.append({'code': code, 'bound': code in bound, 'state': state, 'label': label,
                          'queued': code in self.manual_pending_codes})
        return items

    @property
    def manual_pending_codes(self) -> list:
        failed = set(self.failed_product_codes or [])
        manual = set(self.manual_product_codes or [])
        return [code for code in self.pending_product_codes if code in manual and code not in failed]

    @property
    def effective_bound_count(self) -> int:
        if self.mes_hu_qty is not None:
            return int(self.mes_hu_qty)
        return len(self.bound_product_codes or [])

    @property
    def quantity_summary(self) -> str:
        bound_count = self.effective_bound_count
        pending_count = len(self.manual_pending_codes)
        total_listed = len(self.product_codes or [])
        if self.expected_quantity > 0:
            text = f'已绑 {bound_count} / {self.expected_quantity}'
        elif bound_count > 0:
            text = f'已绑 {bound_count} 件'
        elif total_listed > 0:
            text = f'已录 {total_listed} 件'
        else:
            text = '0 件'
        if pending_count > 0 and (bound_count > 0 or self.expected_quantity > 0):
            text += f'（待绑 {pending_count}）'
        failed_count = len(self.pending_product_codes) - pending_count
        if failed_count:
            text += f'（异常 {failed_count}，待人工处理）'
        return text

    @property
    def rack_slot(self) -> int | None:
        round_id = str(self.rack_round or '').strip()
        if round_id.endswith(':1'):
            return 1
        if round_id.endswith(':2'):
            return 2
        return None

    @property
    def display_rack_code(self) -> str:
        code = str(self.rack_code or '').strip()
        if code:
            return code
        slot = self.rack_slot
        return f'未扫料框码（料框 {slot}）' if slot in (1, 2) else '未扫料框码'

    def __str__(self):
        return f'{self.display_rack_code} [{self.get_seal_status_display()}]'
