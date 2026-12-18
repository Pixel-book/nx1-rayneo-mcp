# Public snapshot validation

## 0.2.2 · 2026-12-18（北京时间）

- Windows Python 3.12 运行服务端隔离套件，共 298 项，296 项通过，跳过 2 项 POSIX 权限检查。未使用真实设备制造超时。
- 合成慢链路覆盖大数据集、断线后补传、快照变化、超限缩页、增量缺页、身份变化及历史核对退避。独立验证交互读取不会等待到期的全量核对。

## 0.2.1 · 2026-12-16（北京时间）

- Ubuntu 24.04 使用隔离网络、回环接口和临时目录。服务端 290 项、手机读取器 121 项、Android 配置 6 项全部通过。Windows 运行同一组检查，通过 410 项，跳过 7 项 POSIX 权限检查。
- 三个真实采集器接入合成断网读端，验证首次失败落库、缺口未关闭、等待不累计、监听恢复、过期重试、租约与身份异常、存储损坏和缺少检查工具。systemd 255 校验 6 个服务和 3 个计时器。瞬时单元实测只有条件脚本返回 75 时才跳过本轮，返回 0、1 或 127 时执行原任务。
- 手机课表 MCP 在本地合成服务上通过 Python SDK 1.26 和 2.3 的初始化、心跳、工具清单和调用检查。未用生产手机模拟断线或开启录音。

## 0.2.0 · 2026-12-15（北京时间）

Ubuntu 24.04 在隔离网络、临时数据目录下通过全部 412 项检查，覆盖 285 项服务端、121 项手机读取器和 6 项 Android 配置测试。两个 MCP 进程内联调通过，未访问正式课堂内容。

Windows 合成环境运行服务器测试 285 项，通过 283 项，跳过 2 项 POSIX 权限检查。运行手机读取器测试 121 项，通过 116 项，跳过 5 项 POSIX 检查。Android 配置检查 6 项全部通过。修正了测试游标尾字符可能与原字符相同的随机失败。

用生成的字幕缓存和真实 SQLite 日志验证 3 小时、12 分钟断线后重启续读、2,000 段多页快照、延迟修订、撤回、裁剪、重传去重和中途换页。另用本地两个 MCP 服务与临时万事屋库联调，验证同一课次只保留一份 AI 笔记，更新到版本 2 后 `study_home` 返回对应摘要，未增加任务。

未用真实录音、真实课堂或生产设备做断网实验。真机连续三小时、后台耗电、实时推送及眼镜显示仍需单独验收。

## 0.1.0

Verified the parameterized public sources on 2026-12-13 (Asia/Shanghai).

| Check | Actual result | Limit |
| --- | --- | --- |
| Android compilation | 0.5.3-public companion built and ZIP-aligned. Unchanged module 0.3.4-public checked by hash | Unsigned and unconfigured |
| Android configuration | 5 Python configuration checks passed | Not runtime OAuth enrollment |
| Android core behavior | 1,924 distinct checks of voice, read-only messaging, state and diagnostics | Includes the unchanged logger suite. No real messages or glasses interaction |
| Network decisions | 50 JVM checks, two-host failure policy, cooldown, network changes and restricted routes | No live radio switching |
| Server on Ubuntu | 257 tests, 256 passed, 1 optional MCP SDK test skipped | Pre-local-todo-sync Ubuntu baseline; re-run pending for new local-first relay test |
| Device readers on Ubuntu | 113 tests passed | Pre-local-todo-sync Ubuntu baseline; re-run pending for new local todo hub tests |
| Server on Windows | 259 tests, 256 passed, 3 skipped | Includes `local_first`/`auto_local_first` relay coordination and unbound pre-write retry; POSIX and optional SDK checks skipped |
| Device readers on Windows | 121 tests, 116 passed, 5 skipped | Includes phone-local bidirectional todo hub, binding adoption/reconcile & loopback auth; POSIX checks skipped |
| Publication | Gitleaks and checks for personal data and private artifacts | Review scope limited to public source files |

See `android/PUBLIC_BUILD_VERIFICATION.json`, `android/PUBLIC_CORE_TEST_VERIFICATION.json`, `device/PUBLIC_OFFLINE_VERIFICATION.json` and `device/PUBLIC_NETWORK_DIAGNOSTICS_VERIFICATION.json` and `server/verification.json` for component detail. CI runs the public Python suites without device credentials. Android core tests require the documented local SDK, JDK and digest-verified JSON test dependency.

The private deployment separately demonstrated authenticated ChatGPT reads of incidents and lifelog, and private issue creation/annotation/readback. Private receipts, account IDs and content are intentionally not published. That does not prove a new installation works before enrollment and hardware testing.

Real mobile stalls, a full three-hour class, manual VPN reconnect, overnight standby and whole-device reboot still require field validation. The public build does not include private deployment credentials.
