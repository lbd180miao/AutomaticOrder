from pathlib import Path
from docx import Document
from docx.shared import Inches, Pt, RGBColor
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

ROOT = Path(r'D:\workspace2\AutomaticOrder')
out = ROOT / 'docs/reports/装箱平台软件项目介绍与标准化建设建议.docx'
d = Document()
s = d.sections[0]
s.page_width, s.page_height = Inches(8.5), Inches(11)
s.top_margin = s.bottom_margin = s.left_margin = s.right_margin = Inches(1)
for name in ['Normal','Title','Heading 1','Heading 2','Header','Footer']:
    st = d.styles[name]
    st.font.name = 'Times New Roman'
    st.font.color.rgb = RGBColor(0,0,0)
    st.element.get_or_add_rPr().rFonts.set(qn('w:eastAsia'), '宋体')
    st.font.size = Pt(12)
    st.paragraph_format.space_after = Pt(6)
    st.paragraph_format.line_spacing = 1.1
d.styles['Title'].font.size = Pt(18)
d.styles['Heading 1'].font.size = Pt(15)
d.styles['Heading 2'].font.size = Pt(12)
for name in ['Heading 1','Heading 2']:
    d.styles[name].paragraph_format.space_before = Pt(12)
    d.styles[name].paragraph_format.keep_with_next = True
for border in d.styles['Title'].element.xpath('./w:pPr/w:pBdr/w:bottom'):
    border.set(qn('w:val'), 'nil')
header=s.header.paragraphs[0]
header.text='AutomaticOrder 装箱平台软件'
header.style='Header'
footer=s.footer.paragraphs[0]
footer.alignment=1
f=OxmlElement('w:fldSimple'); f.set(qn('w:instr'),'PAGE'); footer._p.append(f)
d.core_properties.title='装箱平台软件项目介绍与标准化建设建议'
d.core_properties.subject='接口化、模块化、标准化讨论稿'
d.core_properties.author='Ryan'
def p(t): d.add_paragraph(t)
def h(t): d.add_heading(t,1)
def sub(t, body): d.add_heading(t,2); p(body)
def page(): d.add_page_break()
def table(headers, rows, widths):
    t=d.add_table(rows=1, cols=len(headers)); t.autofit=False
    for c,w,txt in zip(t.rows[0].cells,widths,headers): c.width=Inches(w); c.text=txt
    repeat=OxmlElement('w:tblHeader'); t.rows[0]._tr.get_or_add_trPr().append(repeat)
    for row in rows:
        cells=t.add_row().cells
        for c,w,txt in zip(cells,widths,row): c.width=Inches(w); c.text=txt
    for i,row in enumerate(t.rows):
        for c in row.cells:
            pr=c._tc.get_or_add_tcPr()
            borders=OxmlElement('w:tcBorders')
            for side in ['top','left','bottom','right']:
                el=OxmlElement('w:'+side); el.set(qn('w:val'),'single'); el.set(qn('w:sz'),'4'); el.set(qn('w:color'),'D9D9D9'); borders.append(el)
            pr.append(borders)
            if i==0:
                sh=OxmlElement('w:shd'); sh.set(qn('w:fill'),'EDEDED'); pr.append(sh)
            for para in c.paragraphs:
                para.paragraph_format.space_after=Pt(4)
                for r in para.runs: r.font.size=Pt(10.5); r.bold=(i==0)

d.add_heading('装箱平台软件项目介绍\n与标准化建设建议',0)
p('接口化、模块化、标准化讨论稿')
p('汇报人：Ryan    日期：2026年12月7日')
h('一、项目定位与建设方向')
p('装箱平台软件承担装箱工位的设备通信、视觉检测、产品与料框关联、MES交互及运行记录管理，连接现场执行设备与生产管理系统。下一步建议在保留现有业务能力的基础上，及时梳理业务逻辑，明确模块职责，固化接口和交付标准，使软件更便于维护、联调和后续项目复用。')
p('当前项目已经按设备、视觉、MES、生产、流程、报警等应用组织，并具备设备适配器、业务服务、相机独立进程和MES请求持久化队列等基础。现阶段应重点把已有分层沉淀为稳定约定，并通过测试与现场验收确认边界。目录分开是基础，接口行为一致、异常责任明确和版本可追溯才是后续建设重点。')
table(['建设方向','具体含义','预期价值'],[
('接口化','明确每个模块接收什么、返回什么，以及失败后由谁处理。','更换设备或MES协议时，减少对业务流程的影响。'),
('模块化','每个模块负责一类能力，通过明确的服务入口协作。','定位问题更直接，修改影响范围更容易评估。'),
('标准化','统一流程、数据、配置、日志、测试和交付要求。','减少现场口头约定，降低重复联调和交付差异。')],[1,3.1,2.4])
h('二、本文范围')
p('本文基于当前仓库代码、2026年12月2日DB2点表及现有通信、部署资料整理。项目现状与拟建设方案分别说明；建议接口、实施阶段和验收条目尚不构成已完成承诺。本文未开展真实PLC、相机或公司MES联调，不作为整机验收报告。')

page(); h('三、现有系统组成与业务关系')
p('系统采用Python/Django组织网页和后端服务，以本地数据库保存配置及业务记录。AGV和外部电脑均部署完整应用：AGV自动启动PLC监听，经HTTP向外部电脑提交MES请求；只有外部电脑访问公司MES。外部电脑保留硬件功能，但不自动控制AGV硬件。部署依据见仓库AGENTS.md及《AGV与外部电脑通信》。')
table(['能力模块','当前职责与代码依据'],[
('现场设备通信','设备配置、状态、S7 PLC读写和监听；主要位于apps/devices。'),
('工位流程协调','协调双料框任务、生产/MES/视觉调用及过程状态；主要位于apps/workflow。'),
('视觉与相机','2D泡棉检测、3D料架定位、配方及相机调用；主要位于apps/vision、apps/rvc_camera及设备相机适配器。'),
('生产与MES','产品、料框、配方关联，本地绑定、MES查询、单件上传、封箱和请求队列；主要位于apps/production、apps/mes。'),
('标定、报警与记录','坐标配置、异常记录和追溯数据；主要位于apps/coordinates、apps/alarms、apps/traceability。部分能力保留后端，导航已隐藏。')],[1.35,5.15])
h('四、当前业务逻辑应形成统一基线')
p('按当前《DB块.md》，扫码完成信号用于锁定本次产品条码，结合料箱工作状态确定绑定归属；两个料框分别进行类型查询和封箱处理。3D由各自触发位启动定位，将对应料架层高补偿写入PLC；泡棉检测按触发录制并分析，再反馈结果。各项按各自条件受理，不应在总览图中强行串成单一路径。')
p('必须写清异常分支：两路料箱同时工作且归属不明时拒绝含糊绑定；网络等待不能误报业务成功；任务切换不能覆盖正在执行任务的反馈；3D或泡棉失败应返回本次失败状态。共享完成/结果点位的占用、写入顺序及释放条件，应纳入协议基线。')
p('历史资料存在旧地址及旧泡棉行为说明。后续应指定唯一有效点表，将历史版本显式归档，并让点表、代码配置和测试使用相同版本。')

page(); h('五、模块化：明确职责和修改边界')
p('建议继续采用模块化单体结构，保留相机等已有独立进程边界。优先整理依赖关系和公共服务入口，避免在现场稳定性尚需验证时扩大部署复杂度。以下为目标职责划分。')
table(['模块','应负责','边界要求'],[
('流程编排','任务创建、步骤调度、超时与恢复决策。','不直接解析PLC字节或调用厂家SDK。'),
('设备适配','PLC读写、相机连接采集、设备状态及硬件异常。','输出统一设备结果，不决定产品绑定或封箱。'),
('视觉算法','图像/点云处理、检测判定和定位补偿。','返回结果及质量信息；PLC回写由受控出口执行。'),
('配方与标定','参数校验、版本、启用状态及兼容性。','任务固定使用受理时的有效版本，变化有记录。'),
('生产业务','产品与料框绑定、数量和封箱业务校验。','明确业务数据归属，其他模块经服务访问。'),
('MES集成','业务映射、HTTP转发、MES协议、请求和回执。','隔离公司MES细节，不直接驱动PLC。'),
('报警与追溯','关联事件、错误分类、操作和过程记录。','提供统一记录入口，不反向执行工艺动作。'),
('界面与运维','状态展示、授权操作、配置和诊断。','网页调用应用服务，避免重复实现业务规则。')],[1.1,2.65,2.75])
sub('优先整理现有交叉调用','工位服务目前通过ExistingVisionGateway衔接视觉能力，其中仍调用devices下的定位调试入口。建议把生产与调试共用能力提取为明确的定位服务，两个入口共同调用；同时明确MES本地绑定服务与production之间的数据职责。这是基于当前代码的边界整理建议，不代表相关功能已发生故障。')
sub('模块交付的最小要求','每个模块提供职责说明、对外入口、数据结构、依赖清单、异常规则和可独立执行的测试。业务服务原则上不直接修改其他模块拥有的数据；确需跨模块更新时，由服务方法明确事务和失败后的处理方式。')

page(); h('六、接口化：让协作有固定约定')
p('内部模块优先采用明确的方法接口；跨电脑通信采用已有HTTP通道，跨进程相机服务沿用进程间接口。接口化不意味着把每一次内部调用都改成HTTP。以下名称是建议契约示例，并非当前已发布API。')
table(['建议接口','关键输入','关键输出'],[
('PlcPort.read_snapshot','工位、协议版本','采样时刻、业务信号、连接状态'),
('PlcPort.publish_result','任务号、料框槽位、结果、补偿值','写入/回读状态、错误码'),
('VisionService.locate','任务号、槽位、配方与标定版本','定位状态、坐标单位、补偿数组'),
('VisionService.inspect_foam','任务号、配方版本、检测时长','合格/不合格/未知、原因和结果引用'),
('PackingService.bind','事件号、产品码、料框码、轮次','本地绑定状态、MES请求号'),
('MesPort.submit / query','请求号、动作、业务数据','受理状态、最终业务结果、错误信息')],[2.15,2.15,2.2])
sub('统一字段与状态','建议公共字段包括request_id、task_id、rack_slot、recipe_version、status、error_code和timestamp。按具体接口补充数据，不要求每个接口机械携带全部字段。分清“请求已接收”“执行中”“业务成功”“业务失败”“结果待核实”，禁止把HTTP请求成功等同于MES业务成功。')
sub('统一重试与幂等','同一次业务重试复用请求号，避免重复绑定或重复封箱；新扫码事件即使条码相同，也应按当前业务规则识别为新的事件。MES超时可能意味着远端已处理，必须查询或核实结果后决定重试。网络恢复与硬件动作恢复分别制定规则，不能通过重启服务盲目重放动作。')
sub('统一协议细节','PLC契约记录点位类型、字节序、读写方向、触发条件、结果顺序及超时；视觉契约记录毫米/米、坐标系、层号和无效值含义；MES契约记录业务成功判据、字段映射、认证和版本兼容。与PLC/MES对接方共同评审后再固化。')

page(); h('七、标准化：形成可执行的工程规范')
table(['标准项','建议交付内容','验收方式'],[
('业务流程','正常、等待、失败、恢复流程及双料框归属规则。','逐条走查正常与异常场景，无未定义分支。'),
('接口与数据','接口清单、点表、错误码、状态、单位与版本。','契约测试覆盖成功、失败、超时和非法输入。'),
('配置与配方','角色配置、现场参数、配方/标定版本及变更记录。','缺项可定位；变更可追踪；旧数据升级后可用。'),
('日志与诊断','按任务关联PLC、视觉、MES和操作事件。','可沿一次任务还原触发、执行、回执与异常。'),
('测试与发布','模块测试、模拟联调、实机联调和回归清单。','模拟与实机结果分别记录，不混用通过结论。'),
('部署与运维','双机角色、依赖清单、资源白名单、备份与回退。','新目录启动验证通过，配方标定完整保留。')],[1.05,2.85,2.6])
sub('交付必须遵守的项目约束','两端交付完整应用的未压缩目录；AGV自动监听PLC，外部电脑仅承担其角色允许的自动启动行为。部署包使用资源白名单，仅保留必要标准模板和相机参数；不整目录复制media或2d_SDK，不包含历史图片、采集、诊断图片、点云、临时上传或SDK示例。数据库中的配方、标定数据必须保留。')
sub('建议重点验收场景','覆盖双料框交替及归属冲突、同码再次扫码、重复信号、MES断网重连、请求超时后收到迟到结果、相机采集失败、配方缺失、检测中切换配方、PLC写入/回读失败，以及重启后未完成任务恢复。共享反馈通道须验证等待任务不会清除执行中任务的结果。')
sub('发布门槛以当前证据为准','历史2026年11月19日审计记录包含全量测试失败和迁移差异，后续仓库已有相关迁移变更，不能直接将历史问题列为当前未修复项。建议先重建与当前协议一致的回归基线，区分旧用例失效和真实缺陷，再据当前测试及现场联调结果决定发布。')

page(); h('八、建议实施顺序与讨论事项')
table(['阶段','工作重点','阶段产出及通过条件'],[
('第一阶段\n梳理基线','确认现场流程、当前协议、代码入口及历史差异。','系统结构图、业务流程图、模块清单；各方确认唯一有效协议。'),
('第二阶段\n固化接口','优先梳理PLC、视觉、MES与绑定服务边界。','接口说明和契约测试；替换适配实现时业务语义保持一致。'),
('第三阶段\n渐进整理','按模块提取共用能力，统一状态、错误和配置。','逐项变更记录与回归结果；新旧行为差异可解释、可回退。'),
('第四阶段\n规范交付','完善实机验证、资源审计、升级及回退流程。','双机部署目录、验收记录和运维手册；现场确认后发布。')],[1.1,2.5,2.9])
p('以上按阶段产出推进，具体工期和人员分工需结合现场生产窗口、当前缺陷清单及可投入资源评估。每轮只调整明确边界内的能力，保留可回退版本，避免边整理边无记录地修改现场协议。')
sub('回公司后建议集中确认','一是平台复用范围：服务当前工位，还是面向后续多工位、多机型；二是优先模块：建议先处理PLC、视觉、MES之间的契约；三是责任分工：明确软件、PLC、MES和现场测试的接口责任人；四是发布标准：确定实机测试环境、验收人和可安排的生产验证窗口。')
sub('建议本轮形成的决议','确认“先梳理逻辑、再固化接口、分阶段整理模块”的路径；先完成业务流程、模块边界、接口清单和验收基线四项成果，再据此评估后续工作量。预期以统一接口降低改动影响，以模块边界提高维护效率，以交付标准提高现场一致性。')
h('资料依据与阅读说明')
p('仓库根目录：D:\\workspace2\\AutomaticOrder。现状依据：AGENTS.md；AutomaticOrder/settings.py；apps/devices/services.py及adapters/plc.py；apps/workflow/station_service.py及plc_inputs.py；apps/mes/services.py、remote_client.py、binding_service.py。')
p('业务依据：docs/DB块.md（2026-12-02）及docs/AGV与外部电脑通信.md。历史参考：docs/packaging.md、docs/project-audit-2026-11-19.md；其中旧地址、旧行为及历史测试结果不作为当前验收结论。本文未修改应用代码或运行配置。')
out.parent.mkdir(parents=True,exist_ok=True)
d.save(out)
print(out)
print('Paragraphs:',len(d.paragraphs),'Tables:',len(d.tables))
