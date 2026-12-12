# 手机读取器与主动隧道

本目录是 NX1 项目的公开手机端副本。它读取机主已登录的雷鸟 Android App 本地缓存，通过带认证的 `127.0.0.1:8830` 提供固定接口；SSH 只主动连机主配置的服务器，反向端口也绑定服务器回环地址。没有公网 ADB 或任意 Shell 接口。生产私有目录没有被这些公开配置替换。

已包含录音/转写、最长三小时字幕窗口与分页、全天智记活动缓存、待办缓存与增量游标、限定的原厂副屏操作、蓝牙状态、结构化故障读取。Python 依赖闭包在本目录，运行依赖标准库。原厂 App、账号、配对、ARC APK、模块签名私钥、设备数据库、个人服务器和凭据均不在仓库中。

## 配置与启动

需要机主控制的 Root Android、Termux Python 3.11+ / OpenSSH；编译全天智记只读引擎还需 clang。原厂包名固定为 `com.rayneo.venus.pub`，缓存兼容性来自特定构建，升级后不能保证所有缓存字段或 UI 选择器继续适用。公开副本的合成测试不等于已在其他手机实测。

1. 将本目录复制到手机的准备目录。在该目录运行 `python build_mdbx.py`，从随附公共源码生成 `lifelog_lib/libmdbx.so`。
2. 复制 `device.env.example` 为 `device.env`，填写本机状态目录及回环端口。服务器地址通过 `python configure.py --relay-host relay.example.invalid --relay-port 22` 配置，示例域名必须换成自己的服务器。自定义状态目录时给该命令追加与 `device.env` 一致的 `--state-dir`。
3. 准备独立的 SSH 密钥与核验过的 `known_hosts`，分别放到状态目录的 `id_ed25519`、`known_hosts`，权限600。配置工具生成随机 `records-token`，不会打印它；通过自己的受保护配置流程将对应凭据放入服务端。隧道账号仅允许预期的回环远程转发，不要开放交互Shell。
4. Root 执行 `sh install-device.sh`，仅允许新建模块目录，不覆盖现有安装，也不启动服务。需要启动时执行 `sh /data/adb/modules/android_device_mcp/service.sh`。正常模块启动由设备现有 Magisk/KernelSU 管理；本目录没有安装或修改 Root。

查看可用路径与变量见 `device_config.py` 和 `device.env.example`。`NX1_PUBLIC_URL` 仅配置自有协议客户端的 HTTPS 目标，默认 `.invalid` 域名无法连接。`NX1_RECORDS_TOKEN_FILE` 可指定已有凭据文件。不要把生成的 `device.env`、SSH文件、记录或日志提交回仓库。

停止该模块或暂停隧道不等于停止原厂录音。已有自启动守护会恢复读取器；它不启动麦克风、不定期截图、不重启原厂App。全天智记收听状态不能仅靠麦克风 AppOps 或字幕目录空闲来证明。

## 可选副屏依赖

`nx1_display.py` 使用公共 scrcpy 5.0.1 服务端，Apache-2.0。服务端文件不随仓库打包；从该版本官方发布获取，核对 SHA256 `c7eb9150422554eefd765dde4ec8d9d7c483f6734c8475236d55a6634c9d5582` 后放到状态目录的 `scrcpy-server-v5.0.1.jar`，或设置 `NX1_SCRCPY_SERVER`。对应公开源码提交 `a60891aea193d92e7e5c3942700eca63f9d19a5f`。副屏 UI 操作还需要本仓库另行构建并安装的扩展/模块；纯缓存读取不依赖 scrcpy。

ARC 只作为另行安装的开源应用与协议对端。本目录 `nx1_arc.py` 是本项目编写的 ADB / HTTP 客户端，没有复制 ARC 的 GPL 应用实现。脚本不包含个人 ADB 序列号，USB CLI 必须显式传 `--serial`。

## 数据与覆盖范围

字幕读取的是原厂仍保留的活动窗口；分页、时间轴边界与修订不补造已经缺失的文本。全天智记是独立活动缓存，原厂会清理；返回 `complete_day=false`，接收时间不是音频发言时间。持续保存由服务端 journal 完成。日志仅扫描固定位置及有限字节，轮转、截断和缺失需按返回的 gap 处理；原厂日志不回传原文。自有模块的失败诊断可包含经过净化的本人问句与显示答复，读取必须仍走现有认证。

## 测试与许可证

在本目录运行 `python -B -m unittest discover -s tests -v`。全部夹具为合成文本和临时文件；没有真实联系人、课堂正文、设备数据库或已登录账号。

本项目自有代码使用根目录 Apache-2.0。`third_party/libmdbx` 为原样公开 C 源，版本0.13.12.15，提交 `a729d19e7d67a375b802d1becf6624220b696c3d`，保留其 Apache-2.0 `LICENSE`、`NOTICE`、`COPYRIGHT` 及版本文件；没有打包许可证不同的 Python libmdbx binding。`third_party/scrcpy/LICENSE` 保留 scrcpy 的 Apache-2.0 许可。Hive缓存解码和Isar值布局读取为本项目针对公开格式编写的实现，不含原厂反编译源码。
