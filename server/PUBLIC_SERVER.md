# Server

这是从自有部署提取的公开服务端源码。配置已经参数化，测试只用合成数据；不含原部署配置、生产收据、任务/消息/转写数据库或第三方私有服务源码。公开副本可独立运行测试，接上自己的设备与授权服务后才能验收真实功能。

## 组成与外部依赖

- `app/gateway.py`：Flask MCP 网关。每次工具调用仍先通过 ARC 验证会话，固定白名单分发到设备和外部任务服务。默认仅监听回环地址。
- `capture_service.py`、`live_journal.py`：按需字幕增量保存、修订、时间轴/游标及缺口。自动发现默认关闭，通过 MCP 设置开启。窗口上限三小时；采集成功不代表持续三小时无缺段。
- `lifelog_journal.py`：保存成功读到的官方全天智记缓存片段。空缓存不会删除已保存内容。时间是手机接收时间，不是音频时间；采集间隙和官方已删历史可能缺失。
- `diagnostic_collect.py`、`issue_store.py`、`gateway_issues.py`：低频有界诊断、机器恢复观察、本人补注、附近状态快照。机器恢复不自动把问题标为解决。
- `workbench_bridge.py`、`todo_relay.py`、`operation_store.py`：外部万事屋任务接口、ID 绑定、请求幂等和待重试队列。学习/项目/生活身份保留。新部署不会自动重放原用户的首次归档操作，也不带任何原绑定数据。
- `school_schedule.py`、`school_bells.py`：通过万事屋的学校课表查询及可关闭提醒。未登记课表和没有课程分开返回。
- `school_query_audit.py`、`voice_observation_audit.py`：本地读取自己服务的结构化审计，不取问句正文。服务名可用 `NX1_GATEWAY_UNIT` 配置。

运行依赖 Python 3.11+、Flask、Gunicorn、时区数据。`requirements.txt` 固定本项目使用版本，不表示上游最新版本。Ubuntu 上部署，Windows 可运行大部分合成测试。

外部接口没有随本仓库提供：

| 服务 | 本仓库要求的接口 |
| --- | --- |
| ARC | 经过本地本人批准的 OAuth、`/mcp`、会话鉴权；独立安装官方签名 APK |
| 手机读取器 | `../device` 的受令牌保护固定 `/v1/*` 能力，通过手机主动建立的认证隧道转到 Ubuntu 回环端口 |
| 万事屋 | `workbench_memory_and_tasks`、`workbench_recall_and_devices` 等现有工具；适配代码内明确动作、CAS 版本和设备身份字段 |
| 微信 | Android 扩展使用自身获准的外部 OAuth/MCP；私有 StickOS 服务及账号不在此目录，选候选和拟稿不自动发送 |

## 本地检查

```sh
python3 -m venv venv
venv/bin/python -m pip install -r requirements.txt
venv/bin/python run_tests.py
python3 render_units.py
```

从 `server/` 运行。测试使用临时目录，隔离宿主配置和凭据。跨端诊断契约测试只导入 `../device/device_diagnostics.py` 的解析函数。可选 Python MCP SDK 未安装时跳过 SDK 集成用例；Windows 跳过 Unix 文件权限用例。

## Ubuntu 配置与启动

下面目录都是公开示例，可用 `render_units.py --help` 更改。模板生成只写 `generated/`，不会安装、启动或联系设备。

1. 创建专用系统用户 `android-device-mcp`。将此目录的 `app/` 和虚拟环境放在 `/opt/android-device-mcp/`，源码由部署管理员所有、服务用户只读。
2. 创建 `/etc/android-device-mcp`、`/var/lib/android-device-mcp`、`/run/android-device-mcp`，属主为服务用户，权限 `0700`。把 `server.env.example` 复制为配置目录内的 `server.env`，权限 `0600`，填写自己的 HTTPS 地址和回环端口。
3. 在配置目录提供 **你自己的** `records-token`（与手机读取器配对）及可选 `phone-school-token.sha256`（手机专用令牌 SHA-256）。令牌格式由网关验证，仓库不附默认密钥。需要万事屋时再加入 `yorozuya-token`、`yorozuya-device`；需要双向任务同步时另配置有相应最小权限的 `yorozuya-rayneo-import-token`。所有凭据 `0600`，只给专用用户读。
4. 先让手机主动连接你自己的认证隧道，确认 ARC 和设备读取器分别映射到配置的 Ubuntu 回环端口。这里不提供任意 shell 或公网 ADB；不要把这些回环端口改成公网监听。隧道管理属于外部部署，`_wake_tunnel` 只是可选本地恢复提示，不会自行建立隧道。
5. 运行 `render_units.py`，核对 `generated/`。把 `.service`、`.timer` 安装到 `/etc/systemd/system/`，把 `android-device-mcp.conf` 安装到 `/etc/tmpfiles.d/` 并执行 `systemd-tmpfiles --create`。配置的三种根目录必须与渲染参数一致。
6. `systemctl daemon-reload` 后启动 `android-device-mcp.service`。按实际需要启用 `android-class-capture.service`、`android-lifelog-collect.timer`、`android-diagnostics-collect.timer`；只有外部任务授权/基线已核对时再启动 `android-todo-relay.service`。配置文件缺失会直接失败，不使用生产回退值。
7. 在自己的 HTTPS 虚拟主机内采用 `nginx/android-device-locations.conf.example`，把其中 `example.invalid` 换成自己的域名。该文件是 `server {}` 内的 locations 片段，不含证书或完整虚拟主机。固定前缀 `/android-device`；自定义端口时同步修改此片段。使用 `nginx -t` 后再加载。
8. ARC 的公开基址设为相同的 `https://你的域名/android-device`。MCP 客户端连接其 `/mcp`，走 ARC OAuth 和手机本人批准；OAuth metadata/register/token/authorize 转到 ARC，工具和音频转到网关。代理保留只允许 OAuth JWT 的规则，不能把 ARC 的点对点管理令牌当公网凭据。

本目录提供配置与服务模板，没有替你申请域名/证书、建立 SSH/FRP 隧道或创建外部账号。原始私有部署脚本没有复制进来，避免误连原设备或覆盖既有服务。

## 数据、暂停与恢复

配置和状态目录应仅服务用户可读。SQLite 使用事务和 WAL；备份运行中的库应使用 SQLite backup API，不能只复制主库文件。更新前保存源码版本、配置和一致 DB 快照；回滚代码时保留数据，先停相关 worker，别拿旧代码强行覆盖新 schema。

诊断每分钟有界读取，保存稳定事件 ID 与游标；网络中断会保留错误和待回补范围。普通问题和状态快照保留 14 天，补注/保留标记的记录按 store 规则保留。清理至多每小时一次，即使 MCP 设置暂停采集也继续清理；如果整个 timer 停止，定期清理也暂停。MCP `nx1_diagnostics_settings` 可查询/暂停/恢复读取，用户问题状态保持独立。

全天智记 journal 保存已观察到的原文，不会因为手机清缓存而删除。字幕和全天智记文件应按自己的保留策略管理，不提交 Git。服务内部可返回明确标记为 stale 的缓存，但公网 MCP 仍先验手机/ARC 会话；整机离线时可能直接返回设备离线，不能宣称 ChatGPT 一定能离线读历史。

正文、联系人、令牌、课表、设备身份和原日志均不得放到公开 Issue。公开错误报告可以包含版本、固定错误码、脱敏阶段耗时和复现步骤。新增自有语音诊断正文只在用户明确开启的失败记录路径中处理；原厂日志仅抽取白名单元数据。
