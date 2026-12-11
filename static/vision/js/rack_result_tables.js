(function () {
  'use strict';
  const fmt = (value, digits = 3) => {
    if (!Number.isFinite(value)) return '—';
    const rounded = value.toFixed(digits);
    return Number(rounded) === 0 ? (0).toFixed(digits) : rounded;
  };
  // Show native camera XYZ in the same axis order and signs as the measurement.
  const xyz = values => Array.isArray(values) ? values.map(v => fmt(v)).join(' / ') : '—';
  function cell(row, text, header = false) {
    const item = document.createElement(header ? 'th' : 'td'); item.textContent = text; row.appendChild(item); return item;
  }
  const validXYZ = values => Array.isArray(values) && values.length === 3 && values.every(Number.isFinite);
  const isRivet = (result, reference) => [result, reference].some(item => item?.algorithm_version?.startsWith('rivet_') || item?.points?.some(p => p.name === 'P3' || p.name === 'P4'));
  const absolute = result => result?.output_mode === 'robot_absolute_xyz';
  const isLegacy = (result, reference) => [result, reference].some(item => item?.algorithm_version === 'rivet_relative_v1');
  const pointLabel = (name, names) => `${name.slice(1)} 号 · ${names.length === 4 ? ({P1:'上1', P2:'中上', P3:'中下', P4:'下'}[name] || '') : names.length === 3 ? ({P1:'上', P2:'中', P3:'下'}[name] || '') : names.length === 2 ? ({P1:'上', P2:'下'}[name] || '') : ''}横杆`;
  const statuses = {DIRECT_LOOKUP: '二维直取坐标', ESTIMATED: '邻域估算坐标',
    OK_ESTIMATE: '表面估计通过', SPARSE_ESTIMATE: '稀疏点估计通过', CENTER_CONSENSUS_ESTIMATE: '中心一致估计通过',
    NO_DEPTH: '无有效深度', ONE_SIDED_SUPPORT: '中心单侧支撑',
    INSUFFICIENT_GEOMETRY: '几何支撑不足', UNSTABLE_DEPTH: '深度不稳定'};
  function headers(body, labels) {
    const row = body.closest('table')?.querySelector('thead tr');
    if (row) { row.replaceChildren(); labels.forEach(label => cell(row, label, true)); }
  }
  const resolveXYZ = (point, measurement) => {
    if (point?.success && validXYZ(point.xyz)) return point.xyz;
    const m = measurement?.detections?.find(d => d.name === point?.name)?.measurement;
    return validXYZ(m?.candidate_xyz_mm) ? m.candidate_xyz_mm : null;
  };
  function camera(body, result, reference, names) {
    body.replaceChildren();
    const rivet = isRivet(result, reference) || names.includes('P3') || names.includes('P4');
    if (!result || absolute(result)) {
      headers(body, ['铆钉', '本次相机 XYZ（mm）', '状态']);
      for (const name of names) {
        const point = result?.points?.find(p => p.name === name);
        const row = document.createElement('tr'); cell(row, name, true);
        cell(row, point?.success ? xyz(point.xyz) : '—'); cell(row, point?.status || '未检测');
        body.appendChild(row);
      }
      return;
    }
    headers(body, rivet ? ['铆钉', '标准 XYZ（mm）', '当前 XYZ（mm）', '三维取点状态', '检测分（非概率）', '有效点 / 采样点', '当前减标准 ΔXYZ（mm）'] : ['模板区域', '标准 XYZ', '当前 XYZ', '匹配后点云中心 XYZ', '匹配分数', '差值 ΔXYZ']);
    // Compare successful camera measurements from the template and current frame.
    const compatible = result?.coordinateSystem === 'camera' && reference?.coordinateSystem === 'camera'
      && result?.success === true && reference?.success === true
      && result?.unit === 'mm' && reference?.unit === 'mm';
    for (const name of names) {
      const standardPoint = reference?.points?.find(point => point.name === name);
      const currentPoint = result?.points?.find(point => point.name === name);
      const standard = reference?.coordinateSystem === 'camera' && reference?.success ? resolveXYZ(standardPoint, reference) : null;
      const candidate = result?.registration && !result.success;
      const current = result?.registration && result?.coordinateSystem === 'camera' && ((result?.success && (currentPoint?.success || validXYZ(resolveXYZ(currentPoint, result)))) || candidate) ? resolveXYZ(currentPoint, result) : null;
      // Display measured coordinate differences only; PLC compensation retains its backend gates.
      const delta = compatible && validXYZ(standard) && validXYZ(current)
        ? current.map((value, axis) => value - standard[axis]) : null;
      const row = document.createElement('tr'); cell(row, `${rivet ? pointLabel(name, names) : `模板区域 ${names.indexOf(name) + 1}`}${candidate && !currentPoint?.success ? '（未通过）' : ''}`, true);
      cell(row, validXYZ(standard) ? xyz(standard) : (reference && validXYZ(current) ? '模板未存（请重存模板）' : '—'));
      cell(row, validXYZ(current) ? xyz(current) : '—');
      {
        const region = result?.registration?.regions?.find(item => item.name === name);
        const detection = result?.detections?.find(item => item.name === name);
        cell(row, detection ? (detection.error || statuses[detection.measurement?.status] || detection.measurement?.status || '未检测') : validXYZ(region?.matched_cloud_center_xyz) ? xyz(region.matched_cloud_center_xyz) : '—');
        cell(row, detection?.candidates?.length ? fmt(detection.candidates[0].score, 1) : Number.isFinite(region?.fitness) ? `${fmt(region.fitness * 100, 1)}%` : '—');
      }
      if (rivet) {const m = result?.detections?.find(d => d.name === name)?.measurement; cell(row, m ? `${m.valid_count ?? '—'} / ${m.sample_count ?? '—'}` : '—');}
      cell(row, validXYZ(delta) ? xyz(delta) : '—');
      body.appendChild(row);
    }
  }
  function robotOffsets(robotBody, result, robot, names) {
    robotBody.replaceChildren();
    const rivet = isRivet(result) || names.includes('P3') || names.includes('P4');
    if (!result || absolute(result)) {
      headers(robotBody, ['铆钉', 'X（mm）', 'Y（mm）', 'Z（mm）']);
      for (const name of names) {
        const point = robot?.points?.find(p => p.name === name);
        const row = document.createElement('tr'); cell(row, name, true);
        for (let i=0; i<3; i++) cell(row, point?.success ? fmt(point.xyz?.[i]) : '—');
        robotBody.appendChild(row);
      }
      return;
    }
    headers(robotBody, ['补偿位置', 'ΔX（mm）', 'ΔY（mm）', 'ΔZ（mm）']);
    const legacy = isLegacy(result);
    names.filter(name => !legacy || name !== 'P3').forEach((name, index) => {
      const row = document.createElement('tr'); cell(row, rivet ? `${pointLabel(name, names)} · ${['A', 'B', 'C', 'D'][index]}` : `模板区域 ${index+1}`, true);
      for (let axis=0; axis<3; axis++) cell(row, robot?.success && result?.registration?.quality_passed ? fmt(robot.offsets?.[index]?.[axis]) : '—');
      robotBody.appendChild(row);
    });
  }
  function robotCoordinates(body, result, reference, robot, names) {
    if (!body) return;
    body.replaceChildren();
    const isAbsolute = !result || absolute(result);
    headers(body, isAbsolute ? ['铆钉', '本次机器人 XYZ（mm）'] : ['铆钉', '标准 XYZ（mm）', '当前 XYZ（mm）', 'ΔXYZ（mm）']);
    const sourceNames = ((isAbsolute ? result : reference)?.points || []).map(point => point.name);
    const converted = robot?.coordinateSystem === 'robot_base' && robot?.unit === 'mm';
    const rivet = isRivet(result, reference) || names.includes('P3') || names.includes('P4');
    for (const name of names) {
      const index = sourceNames.indexOf(name);
      const row = document.createElement('tr');
      cell(row, rivet ? pointLabel(name, names) : `模板区域 ${names.indexOf(name) + 1}`, true);
      for (const field of (isAbsolute ? ['current'] : ['standard', 'current', 'offsets'])) {
        const values = converted && index >= 0 ? robot[field]?.[index] : null;
        cell(row, validXYZ(values) ? xyz(values) : '—');
      }
      body.appendChild(row);
    }
    const status = body.closest('section')?.querySelector('[data-robot-coordinate-status]');
    if (status) status.textContent = !converted
      ? (robot?.errorMessage || '完成当前帧检测且标定有效后显示机器人坐标。')
      : (robot.success === false ? '本次转换结果仅供诊断。' : '由相机坐标通过手眼标定及拍照姿态转换至机器人基坐标系。')
        + (robot.same_pose_assumed ? '标准模板未保存拍照姿态，按与当前帧相同的拍照姿态转换。' : '');
  }
  function history(data, robot = data.robot_result) {
    const result = data.result;
    const reference = data.reference?.measurement || result?.reference;
    const points = [...(reference?.points || []), ...(result?.points || [])];
    const present = ['P1', 'P2', 'P3', 'P4'].filter(name => points.some(point => point.name === name));
    let names = present.length ? present : ['P1'];
    if (isLegacy(result, reference)) names = names.filter(name => name !== 'P3');
    camera(document.getElementById('dpXyzBody'), result, reference, names);
    robotOffsets(document.getElementById('dpRobotBody'), result, robot, names);
    robotCoordinates(document.getElementById('dpRobotCoordinatesBody'), result, reference, robot, names);
    const help = document.getElementById('dpHistoryMeaning');
    if (absolute(result)) {
      const heading = document.getElementById('dpHistoryRobotHeading');
      if (heading) heading.textContent = '本次机器人基坐标系坐标（mm）';
      if (help) help.textContent = data.fallback_used ? `铆钉识别 NG，使用料架${data.fallback_source.rack_slot}备用 Z：${data.fallback_source.robot_z.join('，')}；计算偏差：${data.z_compensations.join('，')}` : '本次拍照的绝对 XYZ；无模板、无偏差、不写 PLC。';
      return;
    }
    if (help) help.textContent = (data.is_success === false || data.locate_ok === false ? '本次补偿无效，数值仅供诊断。' : '') + '相机差值为当前坐标减本配方标准坐标；机器人偏差按保存的检测记录显示。' + (data.plc_partial_groups ? '四层料架前两组（A/B）写入 PLC，第三组（C）仅本机保留。' : data.detection_only ? '四层仅显示三组偏差，暂不发送 PLC。' : '');
  }
  function render(root, evaluation, reference, names) {
    const $ = id => root.querySelector("#" + id);
    const result = evaluation?.result;
    const rowLabel = $('dp-result-row');
    if (rowLabel) {
      rowLabel.textContent = ({top: '上排铆钉', bottom: '下排铆钉'})[result?.selected_row] || '';
      rowLabel.hidden = !rowLabel.textContent;
    }
    const teaching = evaluation?.teaching_only === true;
    const rivet = isRivet(result, reference);
    // A newly measured ROI is not comparable with the old saved template.
    window.rackResultTables.camera($('dp-point-results'), result, teaching ? null : reference, names);
    const quality = result?.registration;
    const robot = teaching ? null : evaluation?.robot_result;
    window.rackResultTables.robotOffsets($('dp-robot-results'), result, robot, names);
    robotCoordinates($('dp-robot-coordinates'), result, reference, robot, names);
    $('dp-robot-status').textContent = !result || absolute(result) ? (robot?.errorMessage || '本次机器人绝对坐标；使用所选料架保存的拍照位姿，不写 PLC。') : !quality ? '铆钉检测通过且标定有效后，显示横杆当前坐标与本配方标准坐标在机器人基坐标系中的差值。'
        : !quality.quality_passed ? '当前定位未通过筛选，不输出机器人坐标系偏差。'
          : teaching ? [evaluation.teaching_reason, '铆钉坐标已计算，等待保存标准模板；本阶段尚未进行机器人坐标转换。请确认当前帧为标准位置，保存模板后再点击「开始计算」。'].filter(Boolean).join('；')
          : robot?.success === false ? (robot.errorMessage || '机器人坐标转换失败，接口未提供具体原因，请查看设备日志。')
          : evaluation?.is_success === false || evaluation?.locate_ok === false ? '偏差仅供诊断，本次补偿校验未通过，禁止作为有效补偿发送。'
          : robot?.success ? ((rivet ? (names.includes('P4') && !isLegacy(result, reference) ? 'A/B/C/D 分别对应 1～4 号横杆；' : names.includes('P3') && !isLegacy(result, reference) ? 'A/B/C 分别对应上/中/下横杆；前两组（A/B）可写入 PLC，第三组（C）仅本机保留。' : names.includes('P2') ? 'A 对应上横杆，B 对应下横杆；' : 'A 对应横杆，B 组清零；') + '正值沿机器人基坐标轴正方向。' : '') + (robot.same_pose_assumed ? '基准模板未保存拍照姿态，当前按相同拍照姿态计算。' : ''))
            : '本次未返回机器人坐标转换结果，请重新点击「开始计算」；若仍无结果，请查看设备日志。';
    const failed = !!evaluation && (result?.success === false || quality?.quality_passed === false
      || evaluation.is_success === false || evaluation.locate_ok === false || robot?.success === false);
    const reasons = [];
    const add = value => { if (typeof value === 'string' && value.trim() && !reasons.includes(value.trim())) reasons.push(value.trim()); };
    if (failed) {
      add(evaluation.error_message);
      add(evaluation.failure_reason);
      add(result?.errorMessage);
      (quality?.failure_reasons || []).forEach(add);
      if (robot?.success === false) add(robot.errorMessage || '机器人坐标转换失败，请检查手眼标定和拍照姿态。');
      const limits = quality?.limits || {};
      const checks = [
        ['模板覆盖率', quality?.fitness, limits.min_fitness, true, 100, '%'],
        ...(!quality?.rmse_warning_only ? [['配准残差', quality?.rmse_mm, limits.max_rmse_mm, false, 1, ' mm']] : []),
        ['中心位移', quality?.shift_mm, limits.max_shift_mm, false, 1, ' mm'],
        ['旋转角度', quality?.rotation_deg, limits.max_rotation_deg, false, 1, '°'],
        ['结构约束比', quality?.constraint_ratio, 0.0001, true, 1, ''],
      ];
      checks.forEach(([label, value, limit, minimum, scale, unit]) => {
        if (Number.isFinite(value) && Number.isFinite(limit) && (minimum ? value < limit : value > limit)) {
          const digits = label === '结构约束比' ? 6 : 3;
          add(`${label}不达标：实际 ${fmt(value * scale, digits)}${unit}，要求${minimum ? '至少' : '最多'} ${fmt(limit * scale, digits)}${unit}。`);
        }
      });
      (quality?.quality_warnings || []).forEach(add);
      (quality?.regions || []).forEach((region, index) => {
        if (region.quality_passed === false) add(`区域补充信息（模板区域 ${index + 1}）：${(region.failure_reasons || []).join('；')}；覆盖率 ${fmt(region.fitness * 100, 1)}%，残差 ${fmt(region.rmse_mm)} mm。`);
      });
      const code = evaluation.error_code || result?.errorCode || robot?.errorCode;
      if (code) add(`错误代码：${code}`);
      if (!reasons.length) add('本次检测未通过，检测记录未提供具体原因，请查看设备日志。');
    }
    $('dp-ng-details').hidden = !failed;
    $('dp-ng-reasons').textContent = reasons.map((reason, index) => `${index + 1}. ${reason}`).join('\n');
    $('dp-result-state').textContent = evaluation
      ? result?.registration ? (result.success ? (rivet ? '铆钉检测通过' : '匹配通过') : '检测未通过')
        : result?.success ? '已计算' : `${({'3d':'三维测量失败', input:'输入校验失败', configuration:'配置校验失败', calibration:'标定校验失败'})[result?.stage] || '计算失败'}：${result?.errorMessage || result?.errorCode || '未知原因'}`
      : '待检测';
    if (failed) $('dp-result-state').textContent = 'NG · 检测未通过';
    else if (teaching && result?.success) $('dp-result-state').textContent = '铆钉检测通过 · 待保存标准模板';
    if (!failed && !quality && !evaluation?.result?.errorMessage) {
      $('dp-result-state').textContent = '待检测 · 无需标准模板';
    }
  }
  window.rackResultTables = {camera, robotOffsets, robotCoordinates, history, render};
})();
