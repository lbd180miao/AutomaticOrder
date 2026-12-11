from pathlib import Path
import sqlite3, json, sys
from docx import Document
from docx.shared import Inches, Pt, RGBColor
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

ROOT=Path(r'D:\workspace2\AutomaticOrder')
OUT=ROOT/'output'/'工厂培训'
OUT.mkdir(parents=True,exist_ok=True)
doc=Document()
s=doc.sections[0]
s.page_width=Inches(8.5); s.page_height=Inches(11)
s.top_margin=s.bottom_margin=s.left_margin=s.right_margin=Inches(1)
for name in ['Normal','Title','Heading 1','Heading 2','Caption','Header','Footer']:
    st=doc.styles[name]; st.font.name='Times New Roman'; st.font.color.rgb=RGBColor(0,0,0)
    st.element.get_or_add_rPr().get_or_add_rFonts().set(qn('w:eastAsia'),'宋体')
    st.paragraph_format.space_after=Pt(6)
    st.paragraph_format.line_spacing=1.1
doc.styles['Normal'].font.size=Pt(12)
doc.styles['Title'].font.size=Pt(19)
doc.styles['Heading 1'].font.size=Pt(15)
doc.styles['Heading 2'].font.size=Pt(13)
for n in ['Heading 1','Heading 2']:
    doc.styles[n].paragraph_format.space_before=Pt(12)
    doc.styles[n].paragraph_format.keep_with_next=True
s.header.paragraphs[0].text='AutomaticOrder 自动装箱上位机　工厂培训手册'
s.header.paragraphs[0].runs[0].font.size=Pt(9)
f=s.footer.paragraphs[0]; f.alignment=1
f.add_run('培训版 V1.0　　'); fld=OxmlElement('w:fldSimple'); fld.set(qn('w:instr'),'PAGE'); f._p.append(fld)

def p(t,style=None): return doc.add_paragraph(t,style)
def h(t): doc.add_heading(t,2)
def page(t): doc.add_page_break(); doc.add_heading(t,1)
def source(t):
    x=p('依据：'+t); x.paragraph_format.space_before=Pt(4)
    for r in x.runs:r.font.size=Pt(9)
def table(headers, rows, widths=None):
    t=doc.add_table(rows=1, cols=len(headers)); t.autofit=False
    if widths:
        for c,w in zip(t.columns,widths): c.width=Inches(w)
    for c,txt in zip(t.rows[0].cells,headers): c.text=txt
    for row in rows:
        for c,txt in zip(t.add_row().cells,row):c.text=str(txt)
    for i,row in enumerate(t.rows):
        pr=row._tr.get_or_add_trPr(); pr.append(OxmlElement('w:cantSplit'))
        if i==0:pr.append(OxmlElement('w:tblHeader'))
        for j,c in enumerate(row.cells):
            if widths:c.width=Inches(widths[j])
            cp=c._tc.get_or_add_tcPr(); borders=OxmlElement('w:tcBorders')
            for edge in ['top','left','bottom','right']:
                e=OxmlElement('w:'+edge); e.set(qn('w:val'),'single'); e.set(qn('w:sz'),'4'); e.set(qn('w:color'),'D9D9D9'); borders.append(e)
            cp.append(borders)
            if i==0:
                shade=OxmlElement('w:shd'); shade.set(qn('w:fill'),'E7E6E6'); cp.append(shade)
            for para in c.paragraphs:
                para.paragraph_format.space_after=Pt(4);para.paragraph_format.space_before=Pt(3)
                para.paragraph_format.line_spacing=1.05
                for r in para.runs:r.font.size=Pt(10);r.bold=(i==0)
    return t
def pic(n,title,detail):
    t=table([f'图片占位 {n}：{title}'],[[detail+'\n后续在此插入现场图片，保留图号和说明。']],[6.5])
    t.rows[1].height=Inches(.65)

p('自动装箱上位机工厂培训手册','Title')
p('适用：AGV 控制电脑与外部 MES 电脑')
p('版本 V1.0　编制日期 2026年12月7日')
h('培训目标')
p('操作人员能够完成开机检查、首件确认、生产监控、异常记录和正常关机；设备及工艺人员能够查阅通信点位、配方参数和日志，按权限开展维护。')
h('使用范围')
p('本手册根据当前项目源码、模板界面、plc_db_mapping.json 和本地 db.sqlite3 编制。配置读取不代表已完成现场联机验收；投产前应核对实际交付版本、设备铭牌、IP 和启用配方。界面品牌显示为 AutomaticBoxing。')
p('PLC 表仅列本项目当前启用方案的地址。现场采用其他数据目录或修改点位后，应重新核对本手册。所有图片位置均为待补充说明，不使用模拟截图代替现场画面。')
table(['章节','培训内容'],[
('1','系统架构与设备清单（IP、编号、职责）'),('2','一页纸标准作业流程（开机至关机，可单页打印）'),('3','界面操作手册（检测、视觉、MES、历史、设置）'),('4','视觉、PLC、MES 信号交互表'),('5','参数与配方清单、变更管理'),('6','日志路径、查询方法与异常处理'),('附录','图片补充清单、培训考核与资料依据')],[.65,5.85])
p('现场确认：工位________　软件版本________　设备负责人________\n培训日期________　讲师________　审核人________')

page('1　系统架构与设备清单')
h('1.1　系统架构图')
table(['层级','连接关系与职责'],[
('公司业务网络','公司 MES ⇄ 外部电脑（SOAP / HTTP，业务校验、条码绑定、封箱）'),
('无线通信网络','外部电脑 192.168.3.10:8001 ⇄ 路由器 ⇄ AGV 192.168.3.6\nAGV 经 HTTP 转发 MES 请求，只有外部电脑访问公司 MES。'),
('AGV 控制层','AGV 完整上位机 ⇄ PLC 192.168.192.10:102（S7）\nPLC 提供扫码、料架状态、触发；上位机回写完成、结果和补偿。'),
('视觉采集层','AGV 上位机 ⇄ RVC 3D 相机：铆钉识别、层高定位\nAGV 上位机 ⇄ 海康 2D 相机：泡棉录像、倒伏检测'),
('执行与数据层','PLC 对接机器人、扫码及现场执行机构，具体接线以电气图为准。\n两台电脑各有本地数据库，配方及记录不自动同步。')],[1.05,5.45])
p('两端均部署完整应用。AGV 软件启动后自动监听 PLC；外部电脑保留硬件功能，但不自动控制 AGV 硬件。关闭浏览器不等于停止后台程序。')
pic('01','现场网络与工位全景','建议放一张带编号的现场全景或网络拓扑：标出 AGV、外部电脑、路由器、PLC、2D/3D 相机及左右料架。将无线网与设备网分色。')
h('1.2　通信边界')
p('两端本机操作页面通常为 http://127.0.0.1:8000。外部网关端口为 8001；AGV 上 RVC 相机服务使用本机 8001，外部端手动 RVC 服务使用本机 8002。端口相同但主机不同，不可把相机服务地址当作 MES 网关地址。')
source('AGENTS.md；docs/AGV与外部电脑通信.md；AutomaticOrder/settings.py；build-distributed.ps1。')

page('1.3　设备清单与现场确认')
table(['编号','设备/用途','IP 或连接地址','数据性质'],[
('PC-AGV-01*','AGV 上位机','WLAN 192.168.3.6','部署约定'),
('PC-EXT-01*','外部 MES 电脑','WLAN 192.168.3.10\n网关 TCP 8001','当前网络约定'),
('PLC-01','西门子 S7-1200','192.168.192.10:102\nRack 0 / Slot 1','本地设备表'),
('CAM-3D-01*','RVC 3D 相机','192.168.192.160','当前代码默认值'),
('CAM-2D-01*','海康 2D 相机','192.168.192.253','当前代码默认值'),
('NET-01*','无线/边缘路由器','管理 IP：现场填写________','待现场确认'),
('ROBOT-01*','装箱机器人','IP：现场填写________','由 PLC/现场控制'),
('SCAN-01*','条码读取设备','IP/串口：现场填写________','条码由 PLC 送入'),
('MES-01*','公司 MES 服务','10.252.165.162','当前代码默认值')],[.95,1.4,2.3,1.85])
p('* 为本手册建议的培训编号，不是已核实的设备资产号。设备序列号、资产号、AGV 有线网卡 IP、掩码及网关请由现场补齐。')
p('相机最终地址以“设备设置”及数据目录 camera_network.json 为准。本地 Device 表还含旧相机地址及测试设备，不能直接作为现役相机清单；上表采用现役相机连接配置。')
pic('02','设备铭牌及电脑网卡','将 PLC、2D/3D 相机铭牌与对应 IP 并排标注；附 AGV 的无线网卡、设备网卡截图，标注网卡用途。隐藏密码及网关 token。')
source('db.sqlite3：devices_device；camera_network.py；AutomaticOrder/settings.py；docs/AGV与外部电脑通信.md。')

page('2　一页纸标准作业流程')
p('适用于已验收的自动生产工位。设备送电、急停和机器人回零按现场批准的电气及安全操作规程执行。')
table(['步骤','操作人员动作','确认标准'],[
('① 开机前','检查人员离开危险区、料架及泡棉就位；检查相机无遮挡、线缆连接、磁盘空间。','无未处理设备故障；本班产品和料架已确认。'),
('② 设备送电','按现场规程给控制柜、PLC、相机及网络设备送电；启动外部电脑和 AGV 电脑。','设备与网络就绪。'),
('③ 启动软件','先启动 ExternalControl.exe，再启动 AGVControl.exe；打开本机操作页面。首次部署按交付说明初始化运行环境。','MES 网关可用；AGV 自动监听启动。'),
('④ 开班检查','在“检测”核对 PLC、相机、外部电脑状态；检查当前料架层数、配方、工作料箱和条码。','无离线；每种层数有唯一启用配方。'),
('⑤ 首件确认','按自动流程试生产首框/首件，核对 3D 结果、泡棉结果、条码归属及 MES 回执。','结果正常、归属正确；工艺/班组确认放行。'),
('⑥ 正常生产','监控检测结果与时间；换框时核对新料框码和类型；关注产品绑定及封箱状态。','本轮完成且成功；不把历史 OK 当本轮结果。'),
('⑦ 异常处理','暂停相关自动动作，记录时间、料框号、任务和错误；通知设备/工艺人员。','异常原因消除并验证后恢复；禁止强制改 OK。'),
('⑧ 停产收尾','停止发起新任务；待正在采集/计算任务结束；核对未绑定、未封箱及 MES 待处理项。','未完事项已处理或登记交接。'),
('⑨ 正常关机','先停止现场自动动作，再退出 AGV 程序；确认无待处理通信后退出外部程序；关闭 Windows，按规程断电。','后台程序停止，现场设备处于安全状态。')],[.75,3.65,2.1])
p('关键判读：完成=1 只表示本次处理结束，还必须检查结果位；本地保存不等于 MES 成功；关闭网页不停止 PLC 监听。')
p('班次________　操作员________　首件确认人________　交接异常________')

page('3　界面操作：启动与检测')
h('3.1　启动与导航')
p('正常启动使用已交付程序目录中的 EXE。首次放置部署目录后按交付说明运行“使用包内HALCON启动.cmd”；移动目录或更换 Windows 用户后需重新配置。程序已运行时不要重复启动多个实例。')
p('AGV 主导航包括“检测”“视觉”“MES”“视觉历史记录”“日志记录”“机器人轨迹配方”；右上角齿轮进入“设备设置”。外部电脑可能仅显示 MES 导航，属于角色显示设置。')
h('3.2　检测页 /devices/status/')
table(['动作','查看内容与判断'],[
('1. 查设备状态','检查 PLC、3D/2D 相机和外部电脑；离线时先查连接原因，不凭页面可打开判断设备在线。'),
('2. 查 3D 料架定位','查看 OK/NG/计算中、当前料架、任务时间；展开“查看详情”检查定位数据与失败原因。'),
('3. 查 2D 泡棉检测','等待本轮录像及分析结束，读取最终结果；记录中/分析中不是合格。'),
('4. 查日志','结合本轮触发时间与条码核对过程。发生 NG 时保留现场状态，通知责任人员。')],[1.45,5.05])
pic('03','检测首页与状态卡','插入完整检测页，圈出①设备在线状态 ②3D结果 ③2D结果 ④任务时间 ⑤日志入口。使用同一次现场生产画面。')
pic('04','3D 查看详情及 NG 提示','放 OK 详情和 NG 详情各一张；标出料架1/2、补偿、失败原因和“机器人轨迹配方”恢复提示。')
source('templates/base.html；templates/devices/status.html、latest_inspections.html；docs/packaging.md 启动说明。')

page('3.3　视觉与配方操作')
p('进入“视觉”（/vision/tasks/）查看视觉工作台；配方管理入口为 /vision/recipes/。操作员主要核对配方和结果，编辑、调试由工艺或设备人员执行。')
table(['顺序','操作与验收'],[
('1. 查配方','进入“视觉配方管理”，按名称搜索；核对层数、启用状态、泡棉颜色、算法和检测时间。'),
('2. 核对自动匹配','料框类型查询后自动匹配对应层数的启用配方。每种层数只保留一个启用项；左右料架可共用同层配方。'),
('3. 工艺修改','停线后记录原参数；点编辑，修改并“保存”。变更层数、分割线、颜色或算法后须用现场样件验证。'),
('4. 3D 调试','检查左右料架对应拍照姿态和分割线。像素坐标 X 向右、Y 向下，不是机器人坐标；标定由设备人员维护。'),
('5. 2D 调试','选择与料架层数相符的算法、灰/白颜色和1～10秒检测时间。用正常与倒伏样本验证后恢复自动。'),
('6. 恢复自动','退出手动调试，核对自动模式和配方匹配，再做首件。手动视频回放不回写 PLC。')],[1.0,5.5])
pic('05','视觉配方库及编辑窗口','上半部分放二层/三层/四层配方列表，下半部分放编辑窗口：标出启用、层数、泡棉颜色、算法、检测时间和全局保存路径。')
pic('06','3D 工作台与 2D 调试画面','标注左右料架分割线、识别铆钉；另放泡棉正常与倒伏对照。说明样件、配方和采集时间，不以回放当在线检测。')
source('templates/vision/recipe_management.html；apps/vision/urls.py；docs/DB块.md 的泡棉触发说明。')

page('3.4　MES 查询与异常补录')
p('进入“MES”（/mes/records/）。本页用于查看本地绑定、封箱和通信记录；手动 MES 请求会访问真实业务系统，培训演示应使用批准的测试条码。')
table(['场景','操作方法'],[
('正常查看','在“本地绑定数据”输入料框码/关键字并查询，检查产品条码、绑定状态、封箱状态与区位号。'),
('新增/编辑','点击“新增绑定”或目标行“编辑”，核对料框码与缺失产品码后保存。保存只更新本地，不会自动提交 MES。'),
('手动封箱','经授权后选择目标行“手动封箱”，核对数量及条码，执行确认。程序先预检料架，再绑定新增条码，数量通过后封箱。'),
('完成核对','以返回结果为准，确认封箱成功及区位号；已封箱 OK 的记录不可编辑或重复封箱。'),
('接口通信查看','/mes/communication/ 与 MES 页通信区可选择三类接口，查看请求编号、发送内容、返回结果与异常。'),
('结果未知','超时或断网后先查通信记录和 MES 实际状态，再由责任人员决定补传；不要反复点击封箱或删除记录。')],[1.15,5.35])
p('通信页手动请求只走真实 HTTP/MES 通道，不等于完成 PLC 自动流程，也不自动完成本地生产绑定。不要用接口测试按钮代替正式生产操作。')
pic('07','MES 本地绑定与封箱状态','截取一条成功和一条待处理记录；标出料框码、产品码、数量、封箱状态、区位号及“手动封箱”按钮。')
pic('08','内外电脑通信记录','截取发送请求、返回结果和任务编号；附一条失败记录的错误原因，隐藏认证信息。')
source('templates/mes/record_list.html；docs/AGV与外部电脑通信.md；apps/mes/urls.py。')

page('3.5　历史、设置与 NG 恢复')
h('视觉历史记录')
p('点击“视觉历史记录”（/vision/history/），按页面条件查找故障时间附近的任务，打开结果图或视频。核对料架、配方、任务时间和错误信息，必要时保留记录用于分析。删除历史记录不属于日常生产操作。')
h('设备设置')
p('右上齿轮进入 /devices/settings/。相机 IP 保存后重启软件生效；料架二维识别设置保存后在下一次识别生效。PLC 点位、映射库及手眼标定由设备人员维护，变更前停机并备份。')
h('机器人轨迹配方与定位 NG')
p('进入“机器人轨迹配方”（/devices/robot-trajectory-recipe/），选择料架层数，核对左右料架换算差值；修改后使用“保存当前层数配方”。“手动验证计算”由工艺/设备人员执行。')
p('3D NG 时界面提示到本页复位重写 PLC。设备人员先确认停机和料架归属，测量直尺高度，在“NG重写PLC配置”填入对应数据，再“计算重写PLC”。这会改变 PLC 补偿，必须核对写入与现场验证结果后才能恢复自动。禁止为消除 NG 直接填写猜测值。')
pic('09','历史记录与结果详情','放查询条件、目标记录及关联图片/视频。标出时间、任务号和最终判定。')
pic('10','设备设置和 NG 重写区域','建议两张图：相机IP及PLC点位入口；机器人轨迹配方的层数、左右料架差值和NG重写配置。')
source('templates/devices/settings.html、trajectory_recipe.html；apps/devices/urls.py；apps/vision/urls.py。')

page('4　信号交互表：PLC → 上位机')
p('仅列当前项目 plc_db_mapping.json 的启用方案 primary（页面名称“DB2点位”）。方向以“上位机”为参照。现场交付目录的配置必须与本表一致。')
mapping=json.loads((ROOT/'plc_db_mapping.json').read_text('utf-8'))
cfg=mapping['profiles'][mapping['active_slot']]
def addr(n,typ):
    v=cfg['points'][n]; pref={'Bool':'DBX','Int':'DBW','Real':'DBD','String[20]':'DBB'}[typ]
    return f"DB{cfg['db_number']}.{pref}{v['offset']}"+(f".{v['bit']}" if typ=='Bool' else '')
ins=[('product_barcode','当前产品条码','String[20]','先写条码，再发扫码完成信号。'),('scan_complete','扫码完成','Bool','0→1读取并锁定本次条码；允许同码再次扫码。'),('rack_barcode','料框码1','String[20]','有效新码触发料框1 MES查询。'),('rack_barcode_2','料框码2','String[20]','有效新码触发料框2 MES查询。'),('position_trigger','3D定位触发1','Bool','料架1；高电平一轮仅受理一次。'),('foam_trigger','2D泡棉检测触发','Bool','0→1按当前工作料架配方录像并检测。'),('boxing_trigger','MES封箱触发1','Bool','0→1处理料框1封箱。'),('boxing_trigger_2','MES封箱触发2','Bool','0→1处理料框2封箱。'),('rack_working','料箱1工作中','Bool','持续状态；确定产品归属。'),('rack_working_2','料箱2工作中','Bool','持续状态；确定产品归属。'),('position_trigger_2','3D定位触发2','Bool','料架2；高电平一轮仅受理一次。')]
table(['信号','类型','当前地址','触发/用途'],[(label,typ,addr(n,typ),desc) for n,label,typ,desc in ins],[1.25,.8,1.3,3.15])
p('String[20] 含2字节头，共22字节。输入由 PLC 写入和复位；空码、NoRead 不作为有效业务条码。扫码/封箱建立启动基线，初始高电平不补发；3D 初次读到有效高电平可受理，持续高电平不重复。')
p('正常生产保持唯一料箱工作状态；无工作料箱时可暂存待绑定，归属含糊时会拒绑。两种状态都不能视为 MES 上传成功。')
source('plc_db_mapping.json；apps/devices/plc_db100.py；apps/workflow/plc_inputs.py。')

page('4.2　信号交互表：上位机 → PLC')
outs=[('heartbeat','在线心跳','每0.5秒翻转，PLC检查持续变化。'),('product_mes_upload_done','单件MES上传完成','1=本次绑定上传处理结束。'),('product_mes_upload_success','单件MES上传结果','1=成功，0=失败。'),('rack_done','料框处理完成','1=本次料框处理结束。'),('rack_result','料框处理结果','1=成功，0=失败。'),('position_done','3D定位完成','1=本次定位反馈完成。'),('position_success','3D定位结果','1=成功，0=失败。'),('foam_done','泡棉检测完成','1=本轮检测处理结束。'),('foam_ok','泡棉检测结果','1=合格，其余状态为0。'),('mes_upload_done','MES封箱完成','1=本次封箱处理结束。'),('mes_upload_success','MES封箱结果','1=成功，0=失败。')]
table(['信号（Bool）','当前地址','含义'],[(lab,addr(n,'Bool'),desc) for n,lab,desc in outs],[1.8,1.4,3.3])
table(['信号','类型','当前地址','说明'],[('料架种类1','Int',addr('rack_type_code','Int'),'由MES包装编码映射得出'),('料架种类2','Int',addr('rack_type_code_2','Int'),'对应第二料框')],[1.4,.6,1.4,3.1])
h('完成与结果的使用规则')
p('任务开始先清完成位及结果位；处理结束先写结果，再置完成位。失败也可能“完成=1、结果=0”。两料架共用同类完成/结果位，PLC 要结合触发归属，在下一轮任务前读完本轮反馈。')
p('不得以完成位为1、心跳在线或网页绿色状态单独决定工件放行。应同时检查本轮结果、任务时间和对应料架。')
source('apps/devices/plc_db100.py；apps/workflow/station_service.py；plc_db_mapping.json。')

page('4.3　层高补偿与 MES 业务交互')
table(['补偿变量','类型/单位','料架1当前地址','料架2当前地址'],[(f'Z[{i}]','Real / mm',addr(f'layer_delta_z1_{i}','Real'),addr(f'layer_delta_z2_{i}','Real')) for i in range(5)],[1.15,1.15,2.1,2.1])
p('按当前轨迹页面规则，自动 OK 与人工 NG 重写只写入前“层数减1”项最终补偿，其余项清零；NG 时对应料架5项 Z 值写为999。999 是失败哨兵，不能用于机器人运动。PLC 必须结合本轮完成/成功位读取。具体层序及正负方向须与现场轨迹验收一致。')
table(['接口编号/名称','请求关键字段','返回及用途'],[
('20260801\n待装箱校验','RackCode','PkgTypeCode、RackStatus、IsSealed、HUQty、HUMaxQty；确定料架状态与类型。'),
('20260802\n产品绑定料架','RackCode、Barcode','绑定结果、PartNo、HUQty、HUMaxQty、IsFull；对应单件MES结果。'),
('20260803\n封箱生成区位号','RackCode','BinCode、IsNotTask、TaskGuid；对应封箱结果。')],[1.55,1.5,3.45])
p('业务链：PLC条码/触发 → AGV本地任务 → HTTP外部网关 → 公司MES → 原路返回AGV → 本地记录及PLC反馈。MES校验要求可装箱状态且未封箱；HTTP通信成功不等于业务校验通过。')
p('当前 MES 契约没有视觉结果或报警上传接口，不能把本地视觉记录当成已上传 MES。离线队列或超时记录应保留；结果未知时先核实，避免重复业务。')
source('templates/devices/trajectory_recipe.html；apps/devices/plc_db100.py；mes_gateway_project/mes_client.py。')

page('5　参数与配方清单')
p('以下为2026年12月7日读取的项目本地数据库快照，不代表现场已签核的工艺标准。生产以现场有效配方和首件批准记录为准。')
c=sqlite3.connect((ROOT/'db.sqlite3').as_uri()+'?mode=ro',uri=True)
rows=c.execute('select id,recipe_name,layer_count,enabled,foam_algorithm,foam_color,foam_duration_seconds from vision_racklocationrecipe order by layer_count').fetchall()
table(['ID/名称','层数/启用','2D算法','颜色/时长'],[(f'{r[0]} / {r[1]}',f'{r[2]}层 / '+('启用' if r[3] else '停用'),r[4],f'{r[5]} / {r[6]}秒') for r in rows],[1.65,1.1,1.8,1.95])
h('5.1　MES包装编码到PLC值')
rows=c.execute('select pkg_type_code,rack_type,plc_value,enabled from mes_pkgtypemapping order by plc_value').fetchall()
table(['MES PkgTypeCode','料架类型','PLC值','启用'],rows,[2.3,1.7,1.2,1.3])
p('5LayerRack 映射虽然已启用，但本次读取未发现对应五层视觉配方；不能据此认为五层工艺已经具备投产条件。现有视觉界面主要匹配二/三/四层配方。')
h('5.2　日常核对参数')
table(['项目','当前值/范围','操作要求'],[
('泡棉检测时间','1～10秒；当前三条配方均2秒','不得把程序默认5秒误认为当前配方值。'),
('泡棉颜色与算法','gray灰色；二/三层 rack_2_3，四层 rack_4','换材料颜色或层数必须验证。'),
('相机及PLC地址','见设备清单和当前信号表','设备人员维护，操作员只核对。'),
('MES工厂/产线','代码默认1060 / I004','以外部网关实际配置为准。')],[1.45,2.55,2.5])
source('db.sqlite3：vision_racklocationrecipe、mes_pkgtypemapping；templates/vision/recipe_management.html；AutomaticOrder/settings.py。')

page('5.3　工程参数与变更管理')
table(['参数组','内容/保存位置','变更后检查'],[
('3D相机参数','3d_SDK/rvc.json：曝光、模式、ROI、滤波等；每次拍照重新读取。','采图正常、深度有效、定位重复性达标。'),
('2D相机参数','海康.mfs参数文件；项目默认引用 MV-CS200-10GM_DA1512004.mfs。','曝光与画面清晰；文件名不是现场序列号证明。'),
('3D识别与分割线','配方库及设备设置；像素坐标、层数、匹配阈值、排列规则。','左右料架取点正确，无错层、漏点。'),
('手眼标定与姿态','数据库中的标定和两路拍照姿态。','确认坐标单位、方向、相机固定状态。'),
('轨迹及换算','机器人轨迹配方：各层参数、料架1/2换算差值。','验证补偿计算、写入回读、现场运动。'),
('全局存储路径','视觉配方的系统参数：3D、2D、日志目录。','目录可写、磁盘充足；新采集使用新路径。'),
('网络配置','camera_network.json、agv_gateway.json、gateway.json、deployment.json。','相机、外部网关和角色一致；认证信息不进培训截图。')],[1.2,3.0,2.3])
h('变更流程')
p('① 停止相关自动任务，记录配方ID、原值及原因。② 备份配置与数据库，修改并保存。③ 使用正常和异常样件验证，再核对 PLC 与 MES 结果。④ 由工艺/设备负责人批准后恢复生产，登记版本和首件。')
p('升级或备份应保留数据库内标定和配方。部署仅按资源白名单携带必要标准模板和相机参数，不整体复制 media 或 2d_SDK，不把历史图片、点云和诊断采集打入部署包。数据库应在停止写入后备份，现场数据库不得被开发数据库直接覆盖。')
pic('11','参数签核记录','补充一张现场批准的配方参数表或变更记录，包含原值、新值、原因、验证样件、审核人及日期。')
source('AGENTS.md；docs/packaging.md 的RVC参数来源；templates/vision/recipe_management.html。')

page('6　日志路径与查看方法')
h('6.1　页面查询')
p('点击“日志记录”（/devices/log-records/）→选择日期→选择范围（2D、2D不合格、3D、MES、内外电脑通信、设备连接、料框码、PLC底层读写等）→选择级别→输入料框码或关键字→点击“查询”。')
p('查看时可点“暂停刷新”固定画面；返回生产监控时点“返回实时日志”。先按故障时间查异常，再查前后消息，串起触发、采集、计算、回写和MES返回。')
h('6.2　文件路径')
defaults=c.execute('select log_dir,history_3d_dir,video_2d_dir from vision_plcvisiondefaults where id=1').fetchone()
table(['类别','当前项目配置'],[('程序日志',defaults[0]),('3D历史数据',defaults[1]),('2D录像',defaults[2])],[1.3,5.2])
p('在“视觉配方管理→系统参数”查看实际保存目录，复制路径到 Windows 文件资源管理器地址栏。相对路径以程序数据目录为起点；修改目录后旧文件不会因此全部搬迁。')
p('日志按日期和级别分目录。例如：\nD:\\上位机视觉记录\\logs\\2026-12-07\\Error\\application.log\n同一天还包括“警告”和“INFO”目录。按故障日期查找 server.log、rvc-service.log 等实际生成的文件。')
p('当前文件日志清理策略保留当天及前4天；重要故障应及时另存证据。网页业务记录与文件日志不是同一保存机制，不可推断它们都有相同保留期。')
pic('12','日志页面与文件目录','一张截图展示日期、范围、级别、关键字和查询结果；另一张展示实际logs日期目录及Error/警告/INFO子目录。')
source('log_storage.py；templates/devices/inspection_log.html；db.sqlite3：vision_plcvisiondefaults。')

page('6.3　常见异常与现场交接')
table(['现象','先检查','处理与恢复条件'],[
('PLC离线','电源、网线、192.168.192.10、TCP102、所用网卡；再核对Rack/Slot和DB访问。','由设备人员排查。连接恢复后核对当前电平、条码与任务，不靠盲目重启放行。'),
('2D/3D离线','设备设置IP、供电、占用、驱动；查看相机服务日志。','恢复采集并验证本轮结果后生产。相机离线不代表MES也离线。'),
('3D NG/999','配方层数、铆钉数量、遮挡、姿态及具体失败原因。','按工艺处理；需要人工重写时执行授权测量及验证。不得使用999运动。'),
('泡棉NG/UNKNOWN','泡棉倒伏、颜色、算法、遮挡、录像完整性。','纠正实物或参数后重新触发；未知结果不得判合格。'),
('MES失败/待处理','外部电脑是否开机、网关通信、公司MES返回原因、料框状态及数量。','保留请求编号和本地记录，核实状态后补传；不要重复封箱。'),
('条码无归属','扫码是否有效、工作料箱是否唯一、对应料框码是否有效。','修正源数据与归属，再按流程重新扫码或授权补录。'),
('无历史图/日志','实际保存路径、磁盘可写性、对应日期、是否已清理。','保存现有证据交技术人员；不要随意删除数据库或历史目录。')],[1.1,2.55,2.85])
h('报修时必须提供')
p('发生日期和时间；AGV/外部电脑；料架1/2及料框码；产品码；任务/请求编号；配方名称和层数；错误原文；现场状态；已执行操作；同时间段日志及相关图片/视频。')
p('建议记录格式：时间________　工位________　料框________\n现象________　当前结果________　操作________　接收人________')
p('人员危险或设备失控时，按现场急停和安全规程处理。一般通信/检测异常先停止相关自动动作并保留状态，由授权人员恢复。')

page('附录　图片补充与培训确认')
table(['图号','应补充的图片','标注重点'],[
('01—02','工位拓扑、设备铭牌、网卡','编号、用途、IP；不要展示密码/token'),
('03—04','检测首页、3D详情与NG','本轮时间、料架号、结果与失败原因'),
('05—06','配方列表、编辑窗、视觉工作台','层数、算法、颜色、时间、识别位置'),
('07—08','MES绑定、封箱与通信','料框/产品归属、状态、区位号、请求编号'),
('09—10','历史查询、设备设置、NG重写','目标记录、相机IP、层数与重写区域'),
('11—12','参数签核、日志页面和文件目录','修改记录、查询条件、真实保存路径')],[.8,2.65,3.05])
h('培训实操确认')
table(['考核项目','通过标准','结果'],[
('启动与停止','能区分AGV和外部端；知道关网页不停止监听。','□通过 □重训'),
('结果判断','能区分本轮/历史、完成/成功、本地保存/MES成功。','□通过 □重训'),
('配方核对','正确指出层数、颜色、算法和时长。','□通过 □重训'),
('故障取证','能按日期/条码查日志，找到文件保存路径。','□通过 □重训'),
('异常处置','知道何时停机、联系谁；不擅自改点位或强制OK。','□通过 □重训')],[1.3,3.85,1.35])
p('受训人员________　岗位________　讲师________　日期________')
h('资料依据及维护')
p('本册以当前源码、页面模板及只读数据库快照为依据；章节末列出了对应文件/表名，便于维护人员复核。运行时配置优先于旧文档示例。培训图片补齐后，应由设备及工艺负责人检查并作为现场版本发布。')
p('待现场补齐：设备资产号/序列号、AGV有线网卡、机器人/扫码/路由器地址、安装目录、软件版本、联机验收记录和各图。')
c.close()
path=OUT/'自动装箱上位机_工厂培训手册_V1.0.docx'
doc.save(path)
print(path)
print('tables',len(doc.tables),'paragraphs',len(doc.paragraphs))
