# Server

这是从自有部署提取的公开服务端源码。配置已经参数化，测试只用合成数据；不含原部署配置、生产收据、任务/消息/转写数据库或第三方私有服务源码。公开副本可独立运行测试，接上自己的设备与授权服务后才能验收真实功能。

## 0.2.2 全天智记增量优先

更新 `app/lifelog_journal.py`，保留原部署的目录设置、定时器和数据。采集进程下一次启动即加载新版，已运行的网关需要平滑重载。回滚只需换回上一版脚本并重载网关，无表结构变化。

已有同步水位时，交互读取只请求增量。定时采集先校验并提交增量，再按原周期检查全量，最多使用剩余预算中的 12 秒，分批至多 100 条。响应过大时在同一偏移缩小批次。完整核对超时或远端快照变化时等待 3 分钟再试。通过 `coverage.last_full_at_ms` 和 `coverage.full_refresh_error` 单独核对历史同步结果。增量成功不证明历史完整，首次同步及身份校验失败仍按原逻辑处理。

## 0.2.1 离线等待

更新 `app/collector_ready.py` 和字幕历史、诊断、全天智记三个一次性服务模板，按下文重新渲染并核对路径。先保存原单元再加载新配置，保留现有计时器、网关和实时字幕进程。回退时恢复这三个服务的旧配置并重新加载 systemd，无需更换数据库。

每轮开始时只从原库读异常和租约。首次失败仍由原采集器登记。如果上次离线记录在 30 分钟内、没有采集租约或身份阻断，且 `ss` 确认两条本地转发均未监听，脚本才发出原有隧道恢复提示，返回 75。此时服务显示 `exec-condition`，日志为 `waiting_for_device` 和 `synced=false`。它表示本轮未同步，缺口保持开放。下一轮继续检查，任一监听恢复便运行原任务。满 30 分钟也会重新尝试，仍离线时这次失败会正常上报。

缺少 `ss`、状态不明、租约占用、检测异常或已有其他故障时，条件放行，由原采集器处理。诊断还要求已有可追踪的离线事件，全天智记要求有未关闭的设备离线缺口。手工执行三个采集程序仍走原逻辑。此变更不增加 MCP 工具，不开始新录音。

## 组成与外部依赖

- `app/gateway.py`：Flask MCP 网关。每次工具调用仍先通过 ARC 验证会话，固定白名单分发到设备和外部任务服务。默认仅监听回环地址。
- `capture_service.py`、`live_journal.py`：按需字幕增量保存、修订、时间轴/游标及缺口。自动发现默认关闭，通过 MCP 设置开启。窗口上限三小时；采集成功不代表持续三小时无缺段。
- `capture_preserved.py`：每分钟检查手机已经保存的字幕会话，只导入新建或变更项。账号身份和会话 ID 共同绑定，分批、分页、请求租约和重复读取均做检查；不会新开录音或替换当前捕获。
- `lifelog_journal.py`：保存成功读到的官方全天智记缓存片段。空缓存不会删除已保存内容。时间是手机接收时间，不是音频时间；手机本地缓存过期、采集暂停和本地缺口分别保留，HTTP 成功不等于原始内容新鲜。
- `diagnostic_collect.py`、`issue_store.py`、`gateway_issues.py`：低频有界诊断、机器恢复观察、本人补注、附近状态快照。机器恢复不自动把问题标为解决。
- `workbench_bridge.py`、`todo_relay.py`、`operation_store.py`：外部万事屋任务接口、ID 绑定、请求幂等和待重试队列。学习/项目/生活身份保留。新部署不会自动重放原用户的首次归档操作，也不带任何原绑定数据。设置 `NX1_TODO_RELAY_MODE=local_first` 时，常规双向任务同步让位于手机端本地实时桥接（`device/local_todo_sync.py` ↔ 手机万事屋 App ↔ 云端），避免服务端与手机双写冲突。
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

## 课堂增量归档（0.2.0）

1. 通过 `rayneo_class_capture_status` 取得采集编号。`preserved_history` 中 `retained` 是服务器已留存的段数和首末段起点，旧记录可能为空。`pending_ranges` 仅表示有变化的会话边界。`inventory_stale` 为真时，不能按旧清单判断手机现状。
2. 用 `rayneo_class_capture_read` 的 `view=lesson` 查询课表与断点。跨课时选择一个半开时间窗，后续请求保留该范围并用 `cursor` 传回 `next_cursor`。按 `segment_id` 处理修订和撤回。`cursor_reset` 提示需要重新核对，`replaying_current_snapshot` 表示旧事件已淘汰，改用当前保留片段。未经确认的静音和漏采区间均不计学习时长。
3. 只在本人要求时，用 `workbench_class_note_save` 写入 `capture_id`、`request_id`、标题、学科与正文，可附上最后审阅的 `reviewed_cursor`。更新传回 `expected_version`，省略的已存正文与分栏会保留。超时原样重试。`failed` 表示失败，`unconfirmed` 表示写入尚未核实。
4. 用 `rayneo_class_context` 和本人选定的 `record_ids` 对账。确认后可在保存时给出同一组记录，按 `next_record_offset` 逐页传给 `record_offset`，每一页用新请求编号和上一页回执版本。只补不冲突的定时片段，重叠或未定稿的内容需核对。官版转写没有固定快照，修订后应从首段复核。不自动录音、导出音频、创建任务或生成背诵卡。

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
6. `systemctl daemon-reload` 后启动 `android-device-mcp.service`。按实际需要启用 `android-class-capture.service`、`android-lifelog-collect.timer`、`android-diagnostics-collect.timer`。手机支持 `/v1/caption-preserved` 后，可启用 `android-caption-preserved.timer` 做历史补回；只有外部任务授权/基线已核对时再启动 `android-todo-relay.service`。配置文件缺失会直接失败，不使用生产回退值。
7. 在自己的 HTTPS 虚拟主机内采用 `nginx/android-device-locations.conf.example`，把其中 `example.invalid` 换成自己的域名。该文件是 `server {}` 内的 locations 片段，不含证书或完整虚拟主机。固定前缀 `/android-device`；自定义端口时同步修改此片段。使用 `nginx -t` 后再加载。
8. ARC 的公开基址设为相同的 `https://你的域名/android-device`。MCP 客户端连接其 `/mcp`，走 ARC OAuth 和手机本人批准；OAuth metadata/register/token/authorize 转到 ARC，工具和音频转到网关。代理保留只允许 OAuth JWT 的规则，不能把 ARC 的点对点管理令牌当公网凭据。

本目录提供配置与服务模板，没有替你申请域名/证书、建立 SSH/FRP 隧道或创建外部账号。原始私有部署脚本没有复制进来，避免误连原设备或覆盖既有服务。

## 数据、暂停与恢复

配置和状态目录应仅服务用户可读。SQLite 使用事务，部分库使用 WAL；备份运行中的库应使用 SQLite backup API，不能只复制主库文件。更新前保存源码版本、配置和一致 DB 快照；回滚代码时保留数据，先停相关 worker，别拿旧代码强行覆盖新 schema。

诊断每分钟有界读取，保存稳定事件 ID 与游标；网络中断会保留错误和待回补范围。普通问题和状态快照保留 14 天，补注/保留标记的记录按 store 规则保留。清理至多每小时一次，即使 MCP 设置暂停采集也继续清理；如果整个 timer 停止，定期清理也暂停。MCP `nx1_diagnostics_settings` 可查询/暂停/恢复读取，用户问题状态保持独立。

手机网络守护的固定 `link_*` 故障码归入 `nx1-network`，只记录时间、固定阶段和次数。`link_path_recovered` 关联 30 分钟内最近的同组故障，更新机器恢复观察，不自动把用户问题标成已解决；没有对应故障时只保留有限的恢复元数据。原厂蓝牙、字幕和全天智记日志的归档规则保持独立。

全天智记 journal 保存已观察到的原文，不会因为手机清缓存而删除。字幕和全天智记文件应按自己的保留策略管理，不提交 Git。服务内部可返回明确标记为 stale 的缓存，但公网 MCP 仍先验手机/ARC 会话；整机离线时可能直接返回设备离线，不能宣称 ChatGPT 一定能离线读历史。

全天智记顶层 `stale` 合并服务器读取失败和手机本地 `local_stale`。`coverage.local_collection_paused`、`last_local_success_ms`、`local_error` 表明手机本地采集状态；`coverage.local_gaps` 与 `local_gaps_omitted` 保留手机缺口，原 `coverage.gaps` 仍表示服务器采集缺口。分页时手机状态可以变化，服务端保守合并 stale/暂停标志并去重缺口，避免最后一页恢复健康掩盖前面的缺失。`complete_day` 和 `retention_verified` 始终为 false。

字幕历史通过原 `rayneo_class_capture_status` 的 `preserved_history` 查询最近 20 条元数据，再用其中 `capture_id` 调用原 `rayneo_class_capture_read`。结果明确 `historical=true`、`active=false`、`original_activity=ended_or_unknown`。导入状态为 `preserved`，不表示本人按下停止，也不表示现场仍在录音。当前可用会话范围为空时会如实返回空集。

手动/实时捕获保留 14 天且最多 12 个；手机补回的历史使用独立 14 天/128 个额度，不挤占前者。已过期清理的历史留下小型绑定记录，不因重复同步复活，也不会阻塞后续会话。账号变化或身份不可核验会阻断旧历史正文。历史查询保留最后身份核验时间，不把此前一次成功说成此刻设备在线。

首次从不含历史支持的旧版升级时，等待正在进行的服务器捕获结束，备份状态，再一起更新 `gateway.py`、`capture_service.py`、`capture_preserved.py` 和相应依赖，重新加载网关及字幕 worker 后才开启新 timer。仅替换磁盘文件不会让已运行的 Python worker 自动加载新的保留规则。

暂停历史补回可以执行 `systemctl disable --now android-caption-preserved.timer`，再停止同名 `.service`；已保存数据和原实时捕获不删除。恢复时启用 timer 即可。不要直接退回旧版 `capture_service.py` 后继续运行：旧版把全部捕获合算到 12 个额度，可能误清理原手动捕获；代码级回滚仍需保留分组保护。回滚代码不等于用旧 DB 覆盖后续新增数据。

正文、联系人、令牌、课表、设备身份和原日志均不得放到公开 Issue。公开错误报告可以包含版本、固定错误码、脱敏阶段耗时和复现步骤。新增自有语音诊断正文只在用户明确开启的失败记录路径中处理；原厂日志仅抽取白名单元数据。
