"""
PLC补偿值写入服务

负责将补偿值写入到PLC，供机器人使用
"""
import logging
from typing import Dict, Optional
from datetime import datetime
from django.utils import timezone
from apps.devices.services import get_plc_adapter
from apps.devices.adapters.plc import MemoryPLCTransport
from apps.devices.plc_db100 import normalize_rack_slot, position_z_values
from apps.devices.plc_position_debug import ownership, active, dual_group_position
from apps.devices.log_context import traced

from apps.devices.services import DeviceService
from apps.alarms.services import AlarmService
from apps.core.constants import AlarmSource, AlarmLevel

from .models import RackLocationResult
from .compensation_calculator import CompensationData
from .compensation_service import CompensationService

logger = logging.getLogger(__name__)


class PLCCompensationWriter:
    """PLC补偿值写入器"""
    
    def __init__(self, compensation_service: Optional[CompensationService] = None):
        """初始化PLC写入器"""
        self.device_service = DeviceService()
        self.compensation_service = compensation_service or CompensationService()
        self.alarm_service = AlarmService()
        self.logger = logging.getLogger(self.__class__.__name__)
    
    @traced
    def write_compensation_to_plc(
        self,
        compensation: CompensationData,
        layer_no: int,
        position_no: Optional[int] = None,
        rack_side: str = 'BOTH',
        recipe_id: Optional[int] = None,
        result_id: Optional[int] = None,
        validate: bool = True,
        second_group: Optional[Dict] = None,
        rack_slot: int = 1,
        z_compensations: Optional[list] = None,
    ) -> Dict:
        """
        写入补偿值到PLC
        """
        slot = normalize_rack_slot(rack_slot)
        self.logger.info(
            f"准备写入料架{slot}层高Z补偿到PLC: 层={layer_no}, "
            f"X={compensation.compensation_x:.2f}mm, "
            f"Y={compensation.compensation_y:.2f}mm, "
            f"Z={compensation.compensation_z:.2f}mm"
        )
        from apps.devices.listener_logs import event
        audit = dict(result_id=result_id, recipe_id=recipe_id, layer=layer_no, rack_slot=slot)
        event('plc', '收到补偿写入请求', f'校验并写入料架{slot} Z_{slot}[0..4]', '开始处理', **audit)

        # 验证补偿值
        if validate and not compensation.is_valid:
            error_msg = f"补偿值无效，拒绝写入PLC: {compensation.validation_message}"
            event('plc', error_msg, '校验补偿', '拒绝写入，未操作 PLC', level='ERROR', **audit)
            self.logger.warning(error_msg)

            if result_id:
                self._update_result_plc_status(result_id, 'REJECTED', error_msg)

            return {
                'success': False,
                'rejected': True,
                'error': error_msg
            }

        # 准备PLC数据（本机保留完整 XYZ，写入 PLC 仅写 Z[0..4]）
        plc_payload = {
            'task_kind': 'RACK_3D_LOCATION',
            'rack_slot': slot,
            'side': rack_side,
            'position_no': position_no or 1,
            'layer_no': layer_no,
            'locate_ok': compensation.is_valid,
            'offset_x': round(compensation.compensation_x, 2),
            'offset_y': round(compensation.compensation_y, 2),
            'offset_z': compensation.compensation_z,
            'offset_rz': round(compensation.compensation_rz, 3),
            'confidence': round((
                compensation.confidence_x +
                compensation.confidence_y +
                compensation.confidence_z
            ) / 3, 3),
            'compensation_valid': compensation.is_valid,
            'timestamp': datetime.now().isoformat()
        }

        adapter = None
        try:
            if second_group:
                for axis in 'xyz':
                    plc_payload[f'offset_{axis}2'] = second_group[axis]
            if z_compensations is not None:
                plc_payload['z_compensations'] = list(z_compensations)
            from apps.devices.trajectory import compose, with_recipe_type
            plc_payload = with_recipe_type(plc_payload, slot)
            z_values = compose(plc_payload, rack_slot=slot)
            plc_payload['z_values'] = z_values
            with ownership() as (state, save):
                if active(state):
                    raise ValueError('自动联调运行中，请先停止监听再写入补偿')
                adapter = get_plc_adapter()
                adapter.send_rack_offsets(plc_payload, rack_slot=slot)
            simulated = isinstance(adapter.transport, MemoryPLCTransport)
            message = (
                f'料架{slot}层高Z补偿已写入模拟PLC并回读验证'
                if simulated else f'料架{slot}层高Z补偿已写入PLC并回读验证'
            )
            event('plc', f'料架{slot} Z_{slot}[0..4] 写入并回读一致', '完成补偿回写', message,
                  z_values=z_values, values={'x': plc_payload['offset_x'], 'y': plc_payload['offset_y'], 'z': plc_payload['offset_z']}, **audit)
            if result_id:
                self._update_result_plc_status(
                    result_id,
                    'SIMULATED' if simulated else 'WRITTEN',
                    '',
                    plc_payload
                )

            return {
                'success': True,
                'simulated': simulated,
                'message': message,
                'plc_payload': plc_payload,
                'written_at': datetime.now().isoformat()
            }
        
        except Exception as e:
            error_msg = f"写入PLC异常: {str(e)}"
            event('plc', str(e), '执行补偿回写', '未确认回写成功：' + error_msg, level='ERROR', **audit)
            self.logger.exception(error_msg)
            
            if result_id:
                self._update_result_plc_status(result_id, 'ERROR', error_msg)
            
            return {
                'success': False,
                'error': error_msg
            }
        finally:
            if adapter is not None and not isinstance(adapter.transport, MemoryPLCTransport):
                try:
                    adapter.disconnect()
                except Exception:
                    self.logger.exception('PLC补偿连接释放失败')
    
    def write_compensation_from_result(
        self,
        result_id: int,
        validate: bool = True,
        revalidate: bool = True
    ) -> Dict:
        """从定位结果读取补偿值并写入PLC"""
        try:
            result = RackLocationResult.objects.select_related('recipe', 'rack').get(id=result_id)
            
            if not result.is_success:
                error_msg = "定位失败，无法写入补偿值"
                self._update_result_plc_status(result_id, 'SKIPPED', error_msg)
                return {
                    'success': False,
                    'skipped': True,
                    'error': error_msg
                }

            grouped = dual_group_position(
                {'locate_ok': True, **(result.result_data or {})}, result.recipe,
            )
            if not grouped['is_success']:
                error_msg = grouped['error_message']
                self._update_result_plc_status(result_id, 'REJECTED', error_msg)
                return {'success': False, 'rejected': True, 'error': error_msg}
            
            # Current workbench results store robot_groups, not the old single-group
            # compensation record. The group validator above checks both recipe limits.
            confidence = float(result.confidence)
            compensation = CompensationData(
                compensation_x=grouped['compensation_x'],
                compensation_y=grouped['compensation_y'],
                compensation_z=grouped['compensation_z'],
                compensation_rz=0.0,
                confidence_x=confidence,
                confidence_y=confidence,
                confidence_z=confidence,
                is_valid=True,
            )
            
            # 写入PLC
            from apps.devices.log_context import trace_scope
            with trace_scope((result.result_data or {}).get('trace_id')):
                return self.write_compensation_to_plc(
                    compensation=compensation,
                    layer_no=result.layer_no,
                    position_no=result.position_no,
                    rack_side=result.side,
                    recipe_id=result.recipe_id,
                    result_id=result_id,
                    validate=validate,
                    second_group={axis: grouped.get(f'compensation_{axis}2', 0.0) for axis in 'xyz'},
                    rack_slot=getattr(result.recipe, 'capture_pose_slot', 1) or 1,
                    z_compensations=grouped.get('z_compensations'),
                )
        
        except RackLocationResult.DoesNotExist:
            error_msg = f"定位结果不存在: ID={result_id}"
            self.logger.error(error_msg)
            return {
                'success': False,
                'error': error_msg
            }
        
        except Exception as e:
            error_msg = f"处理定位结果失败: {str(e)}"
            self.logger.exception(error_msg)
            return {
                'success': False,
                'error': error_msg
            }
    
    def batch_write_compensations_for_recipe(
        self,
        recipe_id: int,
        layers: Optional[list] = None,
        validate: bool = True
    ) -> Dict:
        """批量写入配方所有层的补偿值"""
        from .models import RackLocationRecipe
        
        try:
            recipe = RackLocationRecipe.objects.get(id=recipe_id)
            
            if layers is None:
                layers = list(range(1, recipe.layer_count + 1))
            if len(layers) != 1:
                return {'success': False, 'rejected': True,
                        'error': 'DB2 仅存储当前层双组补偿，不支持连续批量覆盖；请按PLC握手逐层写入'}
            
            results = {}
            success_count = 0
            failed_count = 0
            
            for layer_no in layers:
                latest_result = RackLocationResult.objects.filter(
                    recipe_id=recipe_id,
                    layer_no=layer_no,
                    is_success=True
                ).order_by('-created_at').first()
                
                if latest_result:
                    write_result = self.write_compensation_from_result(
                        result_id=latest_result.id,
                        validate=validate
                    )
                    
                    results[layer_no] = write_result
                    
                    if write_result.get('success'):
                        success_count += 1
                    else:
                        failed_count += 1
                else:
                    results[layer_no] = {
                        'success': False,
                        'error': '无定位结果'
                    }
                    failed_count += 1
            
            return {
                'success': failed_count == 0,
                'total': len(layers),
                'success_count': success_count,
                'failed_count': failed_count,
                'results': results,
                'message': f'批量写入完成: {success_count}成功, {failed_count}失败'
            }
        
        except RackLocationRecipe.DoesNotExist:
            error_msg = f"配方不存在: ID={recipe_id}"
            self.logger.error(error_msg)
            return {
                'success': False,
                'error': error_msg
            }
        
        except Exception as e:
            error_msg = f"批量写入失败: {str(e)}"
            self.logger.exception(error_msg)
            return {
                'success': False,
                'error': error_msg
            }
    
    def _update_result_plc_status(
        self,
        result_id: int,
        status: str,
        error_message: Optional[str] = None,
        plc_payload: Optional[Dict] = None
    ):
        """更新结果的PLC写入状态"""
        try:
            result = RackLocationResult.objects.get(id=result_id)
            
            result.plc_write_status = status
            result.plc_error_message = error_message or ''
            
            if plc_payload:
                if not result.result_data:
                    result.result_data = {}
                result.result_data['plc_payload'] = plc_payload
                # The dedicated column was removed by migration 0016.
                result.result_data['plc_written_at'] = timezone.now().isoformat()
            
            result.save(update_fields=[
                'plc_write_status', 
                'plc_error_message', 
                'result_data',
                'updated_at'
            ])
            
        except RackLocationResult.DoesNotExist:
            self.logger.error(f"结果不存在: ID={result_id}")
        except Exception as e:
            self.logger.exception(f"更新PLC状态失败: {e}")
