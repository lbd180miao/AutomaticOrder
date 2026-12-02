# 四层料架缺棉修正验真（v2）

旧版“20段全部正常”结论撤回。用户明确指出第6段右侧未贴泡棉，旧版把该区域当作正常模板是误判。

## 指定缺棉样本检查

`foam_trigger_20261201_163443_29337674c38348e9a4e152b5b8194c15.avi`：第3帧（从0编号为2）、约0.422秒确认右侧缺棉；第4帧为左侧NORMAL、右侧MISSING NG。整段NG锁存，后续出画不会变回OK。

修正图：`tmp/foam_four_v2/replay/clip_06.jpg`。

## 全部视频重新回放

完整解码20段506帧。整段：13正常、2NG、5未确认。逐帧：114 NORMAL、6 NG、386 UNKNOWN。

| 视频时间 | 整段 | 异常类型/侧 | 首次确认NG |
|---|---|---|---|
| 162752 | FALLEN | {'left': None, 'right': 'MISSING'} | {'right': 0.4059999999990396} |
| 162900 | UNKNOWN | {'left': 'COLLAPSED', 'right': None} | {} |
| 163118 | UNKNOWN | {'left': None, 'right': 'COLLAPSED'} | {} |
| 163227 | NORMAL | {'left': None, 'right': None} | {} |
| 163336 | NORMAL | {'left': None, 'right': None} | {} |
| 163443 | FALLEN | {'left': None, 'right': 'MISSING'} | {'right': 0.4219999999986612} |
| 163549 | NORMAL | {'left': None, 'right': None} | {} |
| 163656 | NORMAL | {'left': None, 'right': None} | {} |
| 163901 | NORMAL | {'left': None, 'right': None} | {} |
| 164009 | UNKNOWN | {'left': None, 'right': 'COLLAPSED'} | {} |
| 164117 | UNKNOWN | {'left': None, 'right': 'COLLAPSED'} | {} |
| 164224 | NORMAL | {'left': None, 'right': None} | {} |
| 164330 | NORMAL | {'left': None, 'right': None} | {} |
| 164505 | NORMAL | {'left': None, 'right': None} | {} |
| 164732 | UNKNOWN | {'left': 'MISSING', 'right': None} | {} |
| 164840 | NORMAL | {'left': None, 'right': None} | {} |
| 164948 | NORMAL | {'left': None, 'right': None} | {} |
| 165054 | NORMAL | {'left': None, 'right': None} | {} |
| 165200 | NORMAL | {'left': None, 'right': None} | {} |
| 165304 | NORMAL | {'left': None, 'right': None} | {} |

第1段右侧有同类结构露出，复核为缺棉对照；不是用户独立标注的第二个异常。其他视频尚无逐侧独立真值；上表为算法输出，不能当作准确率。未确认录像不放行。

## 算法和模板修正

- 必须逐侧标注有棉或缺棉；缺棉对照不能提供正常通过证据。旧v1无标注模板拒绝运行四层算法。
- 在模板相似度前独立检查主体内部连续暗色空隙；局部褶皱、纯黑、过曝及无定位不直接判正常。左右采用相同规则。
- 连续3帧、至少0.3秒确认；缺棉使用兼容NG状态FALLEN及defect_type=MISSING，界面明确显示缺棉。
- 录像中确认NG优先；后续未确认异常会阻止更早的正常帧放行。

## 自动检查

原有与新增79项回归通过；追加真实第6段视频及历史标签测试后，相关18项测试通过（含重叠测试）。Django检查、迁移一致性和两份JavaScript语法检查通过。没有连接PLC或修改配方/标定数据库。

## 范围

当前针对已提供的半倾倒与露出暗色结构的缺棉特征。白色背板、全幅缺棉或不同遮挡仍需独立真实样本验证；没有以单个缺棉样本宣称全场景漏检率。标准素材与验真源有重叠，属于同源回归。

模板配置 SHA256：`c4abbcefa479db48cd9c0aef605942149547763c5c9f0152907a3ceb634d5e43`
