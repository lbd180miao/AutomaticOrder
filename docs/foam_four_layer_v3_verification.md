# 四层料架V3重新验真

本次完整重新解码20段、506帧，使用foam-four-layer-v3。不是用旧JSON重贴标签。

整段结果：{'FALLEN': 2, 'NORMAL': 18}。单帧结果：{'FALLEN': 10, 'UNKNOWN': 401, 'NORMAL': 95}。

用户反馈回归：第2段首帧左右OK；第4段第13帧无可靠料架定位，输出未确认；第6段右缺棉仍NG；第8段首帧仍OK。

新增normal_02标准，收紧内点数、分区内点数、仿射角度、有效可见面积及刚性结构相关性，避免背景匹配将检测框带离泡棉位置。二/三层旧算法不变。89项回归测试通过。

| 段 | 视频时间 | 整段 | 单帧统计 |
|---|---|---|---|
| 01 | 162752 | FALLEN | {'FALLEN': 5, 'UNKNOWN': 21} |
| 02 | 162900 | NORMAL | {'NORMAL': 3, 'UNKNOWN': 21} |
| 03 | 163118 | NORMAL | {'NORMAL': 8, 'UNKNOWN': 18} |
| 04 | 163227 | NORMAL | {'UNKNOWN': 22, 'NORMAL': 4} |
| 05 | 163336 | NORMAL | {'NORMAL': 5, 'UNKNOWN': 21} |
| 06 | 163443 | FALLEN | {'FALLEN': 5, 'UNKNOWN': 21} |
| 07 | 163549 | NORMAL | {'NORMAL': 4, 'UNKNOWN': 21} |
| 08 | 163656 | NORMAL | {'NORMAL': 3, 'UNKNOWN': 22} |
| 09 | 163901 | NORMAL | {'NORMAL': 10, 'UNKNOWN': 15} |
| 10 | 164009 | NORMAL | {'NORMAL': 10, 'UNKNOWN': 15} |
| 11 | 164117 | NORMAL | {'UNKNOWN': 19, 'NORMAL': 6} |
| 12 | 164224 | NORMAL | {'NORMAL': 3, 'UNKNOWN': 22} |
| 13 | 164330 | NORMAL | {'NORMAL': 3, 'UNKNOWN': 22} |
| 14 | 164505 | NORMAL | {'NORMAL': 4, 'UNKNOWN': 21} |
| 15 | 164732 | NORMAL | {'NORMAL': 6, 'UNKNOWN': 20} |
| 16 | 164840 | NORMAL | {'NORMAL': 7, 'UNKNOWN': 18} |
| 17 | 164948 | NORMAL | {'NORMAL': 7, 'UNKNOWN': 18} |
| 18 | 165054 | NORMAL | {'NORMAL': 4, 'UNKNOWN': 21} |
| 19 | 165200 | NORMAL | {'NORMAL': 4, 'UNKNOWN': 22} |
| 20 | 165304 | NORMAL | {'NORMAL': 4, 'UNKNOWN': 21} |

未确认不是OK，也不是在目标缺席时强报缺棉。仅在可可靠定位且缺棉证据充分时输出NG。窗口正常是有效连续帧结论，不代表每一帧均正常。用户尚未逐帧确认全部标签，标准素材与视频有重叠，不声称独立准确率。

配置SHA256：a64d0617e97aae21f9ff3a618b06fc2661a14b32f28a262e4f0fbde5a12ba0ce

图片：artifacts/foam_four_v3_results；逐帧JSON：tmp/foam_four_v3/replay。
