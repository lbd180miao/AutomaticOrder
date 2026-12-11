# AGV 机器授权

AGVControl 使用 Ed25519 签名的离线永久授权，绑定硬盘序列号
`A428_B76D_C106_0049.`。序列号比较忽略大小写、空白和分隔符。
授权文件只包含序列号的 SHA-256 指纹；不依赖 WiFi、IP 或联网。
更换绑定硬盘需重新签发。该机制防止普通跨机器复制，不保证抵抗二进制破解或硬件标识伪造。

ExternalControl 不进行机器绑定。两端 EXE 内分别固定角色，修改文件名、
deployment.json 或数据目录不能改变角色。外部端保留完整后端和手动硬件功能，
启动时仍不自动连接 AGV 硬件。外部包本身允许复制，这是未绑定版本的预期行为。

部署时保留 AGV EXE 同目录的 machine-license.json；即使使用 --data-dir，
授权文件仍从 EXE 所在目录读取。校验在服务、相机工作进程、PLC 及开机启动登记之前执行。
授权失败显示错误并停止启动，不提供环境变量或命令行跳过开关。

签发私钥默认位于构建用户的 `.codex/private/AutomaticOrder/license-ed25519.pem`，
不在项目或部署包内。请由软件所有者单独安全备份此文件，勿发给部署电脑。
项目中的 license_public_key.py 仅为公钥。不要重新初始化不同私钥，否则旧程序无法接受新授权。

在持有原私钥的构建电脑上重新签发：

```powershell
.\.venv\Scripts\python.exe tools/issue_machine_license.py --serial "目标硬盘序列号" --output licenses/agv-machine-license.json
.\build-distributed.ps1 -Output "D:\workspace2\AutomaticOrder\delivery\新的目录"
```

构建流程验证源码测试、包内代码、历史资源排除、配方和标定保留。
页面冒烟测试短暂使用签发给构建电脑的授权，并在 finally 中恢复目标授权；
最终交付必须有 machine-license-audit.json 和 BUILD_SUCCESS.txt。
如果构建进程被强制终止或断电，不要交付未完成目录，应使用新目录重新构建。
目标 AGV 上首次启动仍需实机确认 WMI 返回的硬盘序列号一致，以及 PLC/相机功能正常。
