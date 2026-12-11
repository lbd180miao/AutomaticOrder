# 30mm 圆垫片 HALCON 接入

当前料架二维识别由 `rack_rivet_rows.detect_rows` 调用
`apps.vision.algorithms.halcon_rivet.detect_image`，Python 直接执行 HALCON 算子。
原有上下排编号和三维取点继续使用匹配返回的亚像素中心；没有 OpenCV 识别回退。

## 原始文件

- 运行模型：`apps/vision/algorithms/halcon_rivet/assets/30mm圆垫片识别.shm`
- 原始 HDevelop、Tkinter 示例和说明书：`docs/vision/halcon_reference/`
- 模型 SHA256：`f4122a185d6081c80d63202198bab43151115d72aa87c7fa7b62969474ae4344`

上述文件原样复制。运行时读取已有模型，不重新建模；原 HDevelop 中的 F: 图片路径、
建模和交互显示代码是参考流程，不在在线检测时执行。仅模型列入部署资源清单。

默认匹配算子参数依次为：`0, rad(360), 0.9, 1.1, 0.9, 1.1, 0.8, 6, 0.5,
'least_squares', [4,1], 0.75`，初始化设置 `border_shape_models='false'`。
原始灰度图不增强、不缩放、不裁剪。u=Column，v=Row，角度为弧度，分数保留 HALCON 原值。
`radius_px` 仅用于显示与三维邻域取点，由建模外圆半径 20.02 和行列缩放计算，
不是重新找圆所得。上下排分组属于项目业务逻辑，不是原 HDevelop 的匹配算子。

## 运行环境与验证

本机使用 `D:/software/HALCON-19.11-Progress`，安装版本文件为 19.11.0.0。
项目通过 `pythonnet==3.0.5` 在 Python 进程内加载该安装的
`bin/dotnet35/halcondotnet.dll`，调用原生 19.11 算子；不需要 C# 服务或新版
`mvtec-halcon` 包。运行库路径优先读取 `HALCONROOT`，未设置时使用上述本机路径。
加载前设置进程内的 HALCONARCH、PATH 和 DLL 搜索目录，不修改系统环境变量。

2026-12-04 已实际验证：原模型加载、空白图返回零匹配、原 HDevelop 所列的
10 张同名测试图片均返回 6 个匹配。项目 NumPy 输入与 HALCON 原生 ReadImage
输入调用相同算子、相同参数时，Row、Column、Angle、ScaleRow、ScaleColumn、Score
全部逐值一致。详情见本机 `tmp/halcon_1911_replay.json`。
此结果是这 10 张本机图片的回放证据，不代替现场相机与 PLC 联调。

运行库和有效许可仍是必要条件；其他电脑需安装相同版本并设置 HALCONROOT。
程序明确拒绝加载非 19.11 引擎，运行库或许可错误不会退回其他识别算法。
部署资源清单只增加原始 .shm；未复制采集图像或 SDK 目录，未修改数据库标定和配方。
打包环境需安装 requirements.txt 中的 pythonnet；HALCON 运行库由目标电脑安装提供。

## 自动检查

```powershell
.\.venv\Scripts\python.exe manage.py test apps.vision.tests_halcon_rivet apps.vision.tests_rivet_rows apps.vision.tests_rivet_settings --noinput
.\.venv\Scripts\python.exe manage.py check
```

上述单元测试使用模拟接口；真实 HALCON 回放已另外执行，结果见上文。

## 可调匹配参数

设备设置 → 料架二维识别与排列设置中可修改 HALCON 最低匹配分数、最多匹配数量、
起始角度和范围、行列最小/最大缩放、最大重叠、贪婪度、亚像素方法和金字塔起止层。
参数保存于现有 rivet_2d_settings 字段，下次识别读取生效；旧设置缺少字段时使用默认值。
缩放限制在现有模型 0.9–1.1 范围，金字塔为 1–4 层。匹配阈值与排列评分独立。
实图验证：默认检测 6 个；最低匹配分数改为 0.99 后检测 2 个；最多匹配数改为 2 后返回 2 个。

设置页现仅保留 HALCON 匹配参数。旧排列评分、候选截断和双排开关已移除，历史保存值不再加载；自动分排编号采用内部默认策略。

## 全图显示与配方取点

工作台已删除按层数选择识别数量的下拉框。HALCON NumMatches 固定为 0（返回全部匹配），
历史设置中的 halcon_num_matches 不再加载，设置页不再显示数量上限。
二维响应的 matches 保存全部匹配，以 R1…Rn 编号；即使配方分排失败也保留并显示。
机器人／PLC 仍使用原有配方层数、下排取点及 P1/P2/P3 映射，全图 R 编号不会写入 PLC。
历史标注图同样展示全部匹配。验证：单幅测试图返回 6 个，将该图左右拼接后返回 12 个；
配方分排仍各选 3 个。这里的“全部”指达到当前模板匹配阈值的结果，并不保证检出所有实物。

取点规则更新：3D 触发1（左料架）取下排，3D 触发2（右料架）取上排；按触发槽位强制生成配置，覆盖历史 selected_row。全图 R 编号展示不变，所选排从左到右映射 P1/P2/P3。

直线防呆：三点排中点到两端连线的垂直距离默认不得超过 10 基准像素（随图像相对 1440×1080 的尺寸缩放），可在设置页调整。允许整排倾斜；六个以上匹配时三点双排校验失败，不降级到两点组合绕过检查。未通过分排的候选以灰色显示，不参与坐标计算。一、两个点不能单靠共线性验证。

## 可选配方分割线

配方管理的“分割线取点”或工作台“当前配方启用分割线”可切换模式。
在工作台加载图像，选择“编辑分割线”的料架1或2，点击画分割线，再在原图点击两个端点，
最后保存配方。两条线分别保存在 cloud_center_config.divider_lines 的 1/2 键下，
以原图宽高归一化端点保存，可为斜线，不可为竖线；绘制线向图像左右延伸。
开启时触发1只取料架1线下方、触发2只取料架2线上方；线上的点不参与计算。
继续使用直线容差和按配方取左侧前1/2/3个的规则。对应线缺失时拒绝计算，不回退。
关闭时恢复左下排/右上排；已有线保留。只编辑另一条线不会改变当前调试触发槽位。
