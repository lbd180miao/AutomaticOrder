"""Finalize two complete application roles without historical media."""
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path
from packaging_resources import is_visual_data, is_ui_asset, copy_resources
from package_halcon import package_runtime

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import param_storage

OUT = Path(os.environ.get('DISTRIBUTED_OUTPUT', ROOT / 'delivery/full-dual'))
STAGE = ROOT / 'build/distributed_seed'
agv = OUT / 'AGVControl'
external = OUT / 'ExternalControl'
agv_only = '--agv-only' in sys.argv
if not agv_only and external.exists():
    raise RuntimeError('ExternalControl output already exists; use a new release directory.')
if (agv / 'media').exists():
    raise RuntimeError('Deployment output unexpectedly contains media.')
for file in agv.rglob('*'):
    if file.is_file() and is_visual_data(file) and not is_ui_asset(file.relative_to(agv)):
        raise RuntimeError(f'Deployment output contains an excluded file: {file.relative_to(agv)}')
for sidecar in ('db.sqlite3-wal', 'db.sqlite3-shm', 'db.sqlite3-journal'):
    (agv / sidecar).unlink(missing_ok=True)
copy_resources(agv)
# Persist the operator's saved profiles and active selection in both full apps.
mapping = STAGE / 'plc_db_mapping.json'
if mapping.is_file():
    shutil.copy2(mapping, agv / mapping.name)
if not agv_only:
    shutil.copytree(agv, external, ignore=shutil.ignore_patterns('AGVControl.exe', 'ExternalControl.exe'))
    (agv / 'ExternalControl.exe').replace(external / 'ExternalControl.exe')
else:
    (agv / 'ExternalControl.exe').unlink()
shutil.copy2(ROOT / 'licenses/agv-machine-license.json', agv / 'machine-license.json')
shutil.copy2(ROOT / 'docs/machine-licensing.md', agv / '硬盘绑定与授权规则.md')
shutil.copy2(ROOT / 'docs/four_layer_plc_fix.md', agv / '四层补偿修复说明.md')
for folder, role in ([(agv, 'agv')] if agv_only else [(agv, 'agv'), (external, 'external')]):
    if role == 'agv':
        # AGV is shipped as a pure program package without parameters so software
        # updates never overwrite D:\上位机视觉记录\参数 on the AGV computer.
        for relative in param_storage.AGV_EXCLUDED_PACKAGE_FILES:
            (folder / relative).unlink(missing_ok=True)
        for mfs_file in list(folder.glob('*.mfs')) + list((folder / '2d_SDK').glob('*.mfs') if (folder / '2d_SDK').is_dir() else []):
            mfs_file.unlink(missing_ok=True)
        for empty_dir in (folder / '2d_SDK', folder / '3d_SDK'):
            if empty_dir.is_dir() and not any(empty_dir.iterdir()):
                empty_dir.rmdir()
    else:
        # New-install snapshots for ExternalControl must not inherit developer logs/jobs.
        with sqlite3.connect(folder / 'db.sqlite3') as db:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('DELETE FROM workflow_stationcycle')
            db.execute('DELETE FROM devices_plclistenerlog')
            db.execute('DELETE FROM devices_plclogwindow')
            db.commit()
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            db.execute('PRAGMA journal_mode=DELETE')
        for suffix in ('-wal', '-shm'):
            (folder / f'db.sqlite3{suffix}').unlink(missing_ok=True)
    executable_name = 'AGVControl.exe' if role == 'agv' else 'ExternalControl.exe'
    package_runtime(folder, executable_name)
    if role == 'agv':
        (folder / '使用原数据启动.cmd').write_text(
            '@echo off\n'
            'if "%~1"=="" goto usage\n'
            'if not exist "%~1\\db.sqlite3" goto usage\n'
            f'"%~dp0{executable_name}" --data-dir "%~1"\n'
            'exit /b %errorlevel%\n'
            ':usage\n'
            'echo Drag a custom parameter folder onto this CMD file.\n'
            'echo By default AGVControl.exe directly uses D:\\上位机视觉记录\\参数.\n'
            'pause\n', encoding='utf-8-sig')
    else:
        (folder / '使用原数据启动.cmd').write_text(
            '@echo off\n'
            'if "%~1"=="" goto usage\n'
            'if not exist "%~1\\db.sqlite3" goto usage\n'
            f'"%~dp0{executable_name}" --data-dir "%~1"\n'
            'exit /b %errorlevel%\n'
            ':usage\n'
            'echo Drag your OLD application data folder onto this CMD file.\n'
            'echo The folder must contain db.sqlite3 and deployment.json.\n'
            'pause\n', encoding='ascii')
    (folder / 'deployment.json').write_text(json.dumps({
        'role': role, 'plc_auto_start': role == 'agv', 'camera_auto_start': role == 'agv'
    }, indent=2), encoding='utf-8')
    if role == 'external':
        cfg = json.loads((STAGE / 'agv_gateway.json').read_text(encoding='utf-8'))
        cfg['gateway_url'] = 'http://127.0.0.1:8001'
        shutil.copy2(STAGE / 'gateway.json', folder / 'gateway.json')
        (folder / 'agv_gateway.json').write_text(json.dumps(cfg, indent=2), encoding='utf-8')
        (folder / 'MES网关工作台.url').write_text('[InternetShortcut]\nURL=http://127.0.0.1:8001/\n', encoding='utf-8')
    (folder / '部署说明.txt').write_text('''双机完整功能部署包

AGV 参数外置（更新软件永不覆盖参数）：
- AGVControl 为纯程序包，不包含 db.sqlite3、plc_db_mapping.json、camera_network.json、agv_gateway.json、rvc.json、*.mfs 或 Env.json。
- AGVControl.exe 启动时默认直接读写本机 D:\\上位机视觉记录\\参数 目录下的全部参数，运行状态队列库（mes_outbox.sqlite3、foam_ng.sqlite3 等）自动保存在 D:\\上位机视觉记录\\运行数据。
- 首次在新 AGV 电脑部署时，请先将准备好的参数文件夹复制到 D:\\上位机视觉记录\\参数，再启动 AGVControl.exe。若缺少必需参数文件，程序会明确提示并停止启动，不会创建空库误跑。
- 以后升级 AGV 软件时，停掉旧程序后直接替换 AGVControl 文件夹并双击 AGVControl.exe，所有现场参数完整保留。
- ExternalControl（外部电脑）保持程序目录内配置方式不变，打包时自动复用 AGV 参数目录中的配对 token。

机器授权：AGVControl 为离线永久授权，绑定指定 AGV 硬盘，必须保留 EXE 同目录的 machine-license.json；使用 --data-dir 时授权仍从 EXE 目录读取。换硬盘需重新授权，修改 IP 或禁用 WiFi 不影响授权。授权无效时不会启动硬件或登记开机启动。ExternalControl 不绑定机器。两端 EXE 的角色已固定，不能通过改文件名或 deployment.json 互换。

本次泡棉更新：2、3、4 层配方统一只检查左右是否存在泡棉，不检查料架定位、完整性或倒伏形态；保留连续多帧确认。检测页面显示左右标识框和各自 OK/NG，完整显示检测图像。升级后退出旧程序再启动本目录 EXE，并刷新浏览器。

两台电脑均包含完整应用后端；数据库独立，不自动同步。外部电脑界面仅显示 MES，不显示本地绑定数据及其编辑、删除和手动封箱区域；配方和标定数据仍保留。
AGV 电脑：复制 AGVControl 整个文件夹，双击 AGVControl.exe。
外部电脑：复制 ExternalControl 整个文件夹，双击 ExternalControl.exe。
软件自动打开 http://127.0.0.1:8000；外部电脑首页跳转至 MES。
首次部署：将文件夹放到固定位置，运行 EXE 即自动为当前 Windows 用户注册开机登录启动，无需另点启用脚本。
首次启动前先运行“使用包内HALCON启动.cmd”，校验包内 HALCON 19.11 并永久保存当前 Windows 用户的 HALCONROOT、HALCONARCH 和运行库 PATH，无需管理员权限，同时启动程序。重启电脑后可直接运行 EXE。移动目录或更换 Windows 用户后需重新运行一次 CMD。
HALCON 运行库位于 HALCON-19.11-Progress/bin/x64-win64/halcon.dll 和 bin/dotnet35/halcondotnet.dll；环境配置不解决许可证问题，目标电脑仍需有效许可证。
之后开机登录该用户时自动启动 exe 并打开浏览器；无需管理员权限，不会修改 Windows 自动登录设置。
移动目录后运行一次新位置的 EXE，自动更新启动路径。可在 Windows 启动应用中禁用；清理旧版启动项，避免同时启动旧版。
外部软件同时启动 HTTP MES 网关，监听 0.0.0.0:8001。网关工作台在本机 http://127.0.0.1:8001。
无需另开 MESGateway.exe，不要同时运行旧版网关或同一程序多个副本。

通信链路：PLC → AGV → HTTP → 外部电脑 → 公司 MES → 外部电脑 → HTTP → AGV → PLC。
AGV 的 MES 请求只发往 agv_gateway.json 的 gateway_url，不直接访问公司 MES。
AGV 默认地址 192.168.3.6，外部电脑地址 192.168.3.10；若现场不同修改 AGV 的 gateway_url。
外部电脑连接 AGV视觉 WiFi，同时保留公司内网连接；网关通过公司内网访问 MES。
AGV WLAN 192.168.3.6 与外部电脑 WLAN 192.168.3.10 通过边缘路由器连接；确保 AGV 可访问 192.168.3.10:8001，并关闭无线客户端隔离。
外部电脑防火墙允许 AGV 访问 TCP 8001，边缘路由器不要开启客户端隔离。
不要求网关监听 TCP 8000；8000 是各电脑自己的完整软件界面。
外部 gateway.json 配置 MES 地址、工厂、产线、认证；两端 token 必须一致。
本次 MES 工厂编码为 1060，产线 prod_line_code 为 I004。修改 gateway.json 后必须退出并重启外部电脑程序。
若使用“使用原数据启动.cmd”或 --data-dir，网关读取的是原数据目录的 gateway.json；请将该文件的 prod_line_code 改成 I004，不能只修改新程序目录。其他现场配置和数据库保持原值。
外部 agv_gateway.json 指向本机 127.0.0.1:8001，不要改成 AGV 地址。

AGV 随 exe 启动自动监听 PLC，失败每 5 秒重连，日志 logs/plc-listener.log。
PLC 地址以随包 plc_db_mapping.json 的当前激活配置和设备设置页面为准；以下旧默认地址仅作参考。监听 DB2：产品条码 DBB0、料框码1 DBB24、料框码2 DBB46（均 STRING[20]）；扫码完成 DBX22.0、3D DBX68.3、封箱1/2 DBX68.5/68.6、料箱工作中1/2 DBX68.7/69.0。2D 泡棉 DBX68.4 上升沿触发录制 5 秒并分析本次录像。
七个 Bool 启动/重连先建立基线，只接受实际 False→True；保持 True 不重复，上位机不复位输入。PLC 先写完产品条码再置扫码完成位，下次扫码前复位；高低电平均须保持到上位机采样可见。
两路料框码分别按上次有效值去重，空值/NoRead不清除有效料框码；恢复原码不重复查询MES。
料框码1/2变化分别查询MES第1接口，映射后分别写 DBW98/100 料架种类。
产品更新以扫码完成 DBX22.0 上升沿为准，触发后重新读取 DBB0 的22字节并锁定本次条码，不再比较字符串变化。等待对应料箱工作中上升沿绑定并上传；工作中信号可与扫码完成同时上升或晚于扫码完成。
MES 手动封箱只提交人工补录且未失败的条码；已失败条码保留记录并等待人工处理，补录替代条码后再封箱。每次新扫码允许相同产品码再次绑定并独立上传MES；没有新扫码时，重复工作中信号不重发。空码/NoRead扫码清除待绑定资格，需重新有效扫码。产品主记录仍按条码唯一，同框重复扫码不增加唯一产品数量，换框绑定更新产品当前料框。
封箱1/2上升沿分别锁定对应料框，调用MES第3接口；任务排队不改变条码归属。
3D 工作台只显示机器人绝对 XYZ，不直接写入 PLC；自动生产使用对应层数的高度配方计算偏差，向配方指定 DB 的 DBD102/106/110/114/118 写入 5 项 REAL，向零取整后逐值回读确认。AGV监听在线且检测到外部电脑在线时，每0.5秒翻转 DB2.DBX70.0 心跳（False→True→False循环）；拍照和MES处理期间仍更新，PLC无需周期清零。若 AGV 检测到外部电脑不在线，则停止发送 PLC 心跳（清零并不再翻转），待外部电脑恢复在线后自动恢复心跳。除这些输出、泡棉结果 DBX96.1 和两路料架种类外，不读写其他反馈或锁定位。
单路失败记录报警，不阻断独立视觉通道。MES结果不明时先核对，不重复提交。
报警记录可展开详情，按单个年月日查询当天记录。NoRead 是扫码失败标记，不作为料框码提交 MES。
独立输入采样在相机计算期间继续运行；PLC 读写仍串行，避免通信并发冲突。
不再监听旧料框到位和配方校验触发位；装箱完成调用 MES 第三接口获取区位号并保存料框/轮次关联。
外部端启动时保持 PLC 和相机自动启动关闭，避免争抢同一硬件；仍可按需手动使用。
AGV 随程序持续监听，旧环境变量中的关闭标记不能关闭 AGV 自动监听；外部端保留手动操作。
外部端如需手动启动 RVC 相机服务，使用本机 8002 端口，避开 MES 网关的 8001。
3D 由 PLC 触发拍照定位，按工作中信号选择料框1/2各自的默认视觉配方；定位任务锁定触发时料框。2D 相机等待 DB2.DBX68.4 上升沿，录制 5 秒后仅分析本次录像；自动模式回写 DB2.DBX96.1（合格=1，其余=0），手动调试连续观察但不回写。录像及同名 JSON 保存到应用相对目录 2d_SDK/pic，自动清理超过两天的本功能记录；新触发清除旧结果，完成结果保持至下一次触发或失效。忙碌时不排队补拍，需检测完成后重新触发。每次确认 NG 的结果和时间保存到数据目录 foam_ng.sqlite3，检测页日志可查看当天记录；后续 OK 不删除 NG 历史。
双料框业务事件固定采用上升沿模式，默认视觉配方选择按当前工作中信号电平切换；禁用旧高电平重复业务调试。
两层/三层/四层分别检测1/2/3颗横杆铆钉，通过已激活手眼标定和对应拍照位姿计算机器人绝对 XYZ，无需重新示教历史模板。工作台不回写 PLC；自动生产根据机器人轨迹配方的标准高度与换算差值计算相邻层偏差。识别无效时仅允许使用已保存的对应料架、层数备用 Z；标定或拍照位姿无效时禁止备用计算。配方页面为 /devices/robot-trajectory-recipe/。
历史左侧为相机 2D 原图，右侧为配方 ROI 标注 2D 图；旧记录未保存 2D 图时无法还原。
料框1/2默认视觉配方及灰色/白色选择随数据库交付；工作中信号 DBX68.7/69.0 分别切换，均低保持上次选择，同时有效暂停自动配方选择。2D 手动调试可独立选配方，退出后恢复默认。配方缺失或停用时不输出有效检测结果；选择有效默认配方后自动服务重试。
关闭浏览器不退出程序，关闭程序控制台才停止服务。
主服务异常退出时窗口保留，显示退出码，按回车关闭；不要把退出码提示当成仍在运行。
排查日志：logs/server.log、startup-error.log、native-crash.log、rvc-native-crash.log。
相机未连接不影响网页运行；相机进程故障仅重启相机，不自动重启主程序或重复硬件任务。
3D 相机连接启用后每 5 秒检查，断线或启动时连接失败会持续重试；采集失败重建连接并重试一次。按原相机序列号恢复，手动断开后暂停自动重连，重新点击连接后恢复。
相机厂家驱动需在连接相机的电脑安装；完整复制文件夹，无需 Python。

本次部署包仅按资源白名单保留当前连续检测和铆钉算法必需的标准模板（旧版 2D 原图与掩膜不随包交付），排除历史采集、诊断图片、点云、离线包和 SDK 示例。
AGV 端参数（数据库标定/配方/轨迹/映射、PLC 点位、相机 IP、3D/2D 相机参数文件及网关配置）统一外置在 D:\\上位机视觉记录\\参数，不随 AGVControl 程序包打包覆盖；外部端随包保留初始数据库与网关配置。
resource-manifest.json 记录本次媒体资源清单。
升级前停服并确认 D:\\上位机视觉记录\\参数 完整，直接替换程序目录即可。

验收：先启动外部软件，再启动 AGV 软件。
AGV MES 页面 → AGV电脑与外部电脑通信 / 网关连接状态：测试网关连接、运行通信自检。
外部 MES 网关工作台：测试 MES 连接。之后使用真实料框码进行只读查询，最后做 PLC 触发联调。
断网任务保留并恢复；MES 写操作结果不明确时需核对，不能盲目重复绑定/封箱。
''', encoding='utf-8-sig')
print('Created complete uncompressed deployments:', agv if agv_only else OUT)
