# 微信 MCP 适配合同

本项目公开的是手机客户端、眼镜交互和设备网关，不包含微信服务端实现，也不提供微信登录凭据或微信官方接口权限。编译 APK、部署设备网关之后，仍需要一个**本人已授权、能够实际读取微信并取得发送回执的外部服务**。只实现下面的 JSON 外壳，不能获得微信访问能力。

本文依据公开 companion 0.5.1 源码描述客户端实际调用的合同，不代表外部服务的完整工具目录，也不承诺未实现的群聊、附件发送或任意微信操作。所有账号、联系人、消息、游标和回执示例均为合成数据。

## 1. 对接位置与源码

在 [Android 配置](../android/config.example.json) 中设置自己的 `wechat_origin`，按 [Android 构建说明](../android/README.md) 配置签名并构建。该值是固定 HTTPS origin，例如保留域名 `https://wechat.example.invalid`；默认域名不可用。客户端派生以下地址，不接受每次请求传入任意地址：

| 用途 | 相对 origin 的路径 |
| --- | --- |
| MCP resource | `/wechat/mcp` |
| OAuth issuer | `/oauth/wechat` |
| 注册、授权、换取令牌、撤销 | `/oauth/wechat/register`、`/authorize`、`/token`、`/revoke`；后面三项同样位于 `/oauth/wechat` 下 |

实现时以这些公开文件为准：

- [WechatWire.java](../android/companion/src/io/seagull/nx1/display/WechatWire.java)：固定地址、OAuth、工具白名单、JSON-RPC 和错误识别。
- [WechatInbox.java](../android/companion/src/io/seagull/nx1/display/WechatInbox.java)：本机授权、refresh grant、调用预算和聚合能力选择。
- [WechatReadAdapter.java](../android/companion/src/io/seagull/nx1/display/WechatReadAdapter.java)：身份、消息锚点、分页、聚合回包校验。
- [WechatContactCandidates.java](../android/companion/src/io/seagull/nx1/display/WechatContactCandidates.java)：近音、口述数字、候选校验。
- [ConversationVoice.java](../android/companion/src/io/seagull/nx1/display/ConversationVoice.java) / [WechatConversationState.java](../android/companion/src/io/seagull/nx1/display/WechatConversationState.java)：编号、历史页、草稿和本轮状态。
- [WechatVoice.java](../android/companion/src/io/seagull/nx1/display/WechatVoice.java) / [WechatVoiceStore.java](../android/companion/src/io/seagull/nx1/display/WechatVoiceStore.java)：发送前检查、绑定回执和持久幂等记录。
- [WechatProjection.java](../android/companion/src/io/seagull/nx1/display/WechatProjection.java)：独立的只读待回复预览及监听范围。

## 2. HTTP、MCP 与 OAuth

当前客户端使用无会话头的 HTTP POST JSON-RPC：先 `initialize`，再 `notifications/initialized`，随后 `tools/call`。初始化请求版本为 `2025-06-18`，也接受服务端选择 `2025-03-26` 或 `2025-11-25`。后续携带 `MCP-Protocol-Version` 和仅发往 MCP resource 的 Bearer。需要服务端会话 ID 的实现须另外适配，当前客户端不保存 `Mcp-Session-Id`。

非空成功回包必须为 `Content-Type: application/json`、不超过 1 MiB；不跟随 HTTP 重定向。虽然 Accept 包含 `text/event-stream`，当前解析器**不能读取 SSE 流**。工具结果必须有对象类型的 `result.structuredContent`，仅返回 `content[].text` 不够。JSON-RPC 的 `id` 必须与请求一致。

```json
{
  "jsonrpc": "2.0",
  "id": 3,
  "method": "tools/call",
  "params": {"name": "wechat_get_connection_status", "arguments": {}}
}
```

```json
{
  "jsonrpc": "2.0",
  "id": 3,
  "result": {
    "isError": false,
    "structuredContent": {
      "accountId": "synthetic-account-a",
      "authenticated": true,
      "identityVerified": true,
      "state": "online"
    }
  }
}
```

下文的回包示例均指 `structuredContent` 内部对象。

OAuth 是 public client + authorization code + PKCE S256，不使用嵌入 APK 的 client secret：

- `/register` 接收 `client_name`、`redirect_uris`、`token_endpoint_auth_method:"none"`、`grant_types:["authorization_code","refresh_token"]`、`response_types:["code"]`；返回 `client_id` 和 `token_endpoint_auth_method:"none"`。
- 注册的 loopback URI 为 `http://127.0.0.1/nx1-wechat-oauth`，语音授权为 `/nx1-wechat-voice-oauth`。实际授权请求带本机随机端口，因此服务端须支持这类 loopback 端口变化，不能放开到任意主机或路径。
- `/authorize` 请求包含 `client_id`、`redirect_uri`、`response_type=code`、`resource`、`scope`、`state`、`code_challenge`、`code_challenge_method=S256`。回调须包含匹配的 `state` 和 `iss`，`iss` 必须是上面的完整 issuer；重复参数、错误路径、外部回调地址会被拒绝。
- `/token` 接收表单，包含 `client_id`、`resource` 和相应 grant 字段。授权码兑换包含原 `redirect_uri`、`code_verifier`；refresh 包含 `grant_type=refresh_token`、`refresh_token`。
- token 回包包含 `access_token`、`refresh_token`、`token_type:"Bearer"`、`expires_in`（1 至 31536000 秒）及 `scope`。scope 按集合严格匹配：只读为 `wechat:read offline_access`；语音为 `wechat:read wechat:send offline_access`。额外或缺少 scope 都会被拒绝。
- `/revoke` 接收表单 `client_id`、`token`、`token_type_hint=refresh_token`，2xx 即可，响应正文不使用。明确的 token endpoint HTTP 400/401 + `error:"invalid_grant"` 才触发过期授权处理，普通超时或代理错误不等同于用户撤销。

`wechat:send` 只表示授予了发送能力；具体会话仍须通过下文的直接发送授权检查。

## 3. 客户端会调用的工具

参数列是本客户端实际发出的参数，不能据此推断服务端允许任意其他值。`cursor` 均为可选且不透明；首次调用省略。

| 工具名 | arguments | 用途 |
| --- | --- | --- |
| `wechat_get_connection_status` | `{}` | 在线状态与当前账号身份 |
| `wechat_get_listening_rules` | `{}` | 只读预览的可监听会话范围 |
| `wechat_list_chats` | `limit:40, includePreview:false, cursor?` | 原生会话目录和最新消息锚点 |
| `wechat_get_messages` | `chatId, source:"native", limit:1 或 10, cursor?` | 锚点核对或选中会话正文 |
| `wechat_get_voice_inbox_page` | `mode:"pending" 或 "recent", limit:0..3, budgetMs:1000..6000, cursor?` | 语音会话聚合分页 |
| `wechat_get_voice_contact_candidates` | `query, limit:3, budgetMs:1000..6000` | 近音/口述数字联系人候选 |
| `wechat_search_contacts` | `query? , limit:200, cursor?` | 旧精确查找及本地候选算法的基础接口 |
| `wechat_list_send_whitelist` | `chatId` | 本次会话直接发送授权 |
| `wechat_send_message` | `chatId, text, idempotencyKey, requireDirect:true` | 已明确收件人与正文的单条文本发送 |
| `wechat_get_send_status` | `approvalId` | 查询同一次发送的回执 |

**当前语音连接将 `supportsInboxPage()` 和 `supportsContactCandidates()` 固定为 true。** 因此正常语音路径必须实现两个聚合工具；只提供 `list_chats` / `search_contacts` 不会在“工具不存在”时自动降级。源码中的旧路径可用于另外开发适配器，不能当作当前成品已具备能力协商。当前调用层也不通过 `tools/list` 自动改写工具名。

### 基础只读回包

`wechat_get_connection_status` 如第 2 节示例。读取前后的 `accountId` 必须一致；`authenticated`、`identityVerified` 必须为布尔 true，`state` 必须为 `online`。字段反映真实授权与账号核验，不能仅因服务 HTTP 可达就填 true。

`wechat_list_chats` 返回 `items` 和 `nextCursor`，可附 `coverage:{"partial":false}`。单聊条目使用 `id`、`kind:"direct"`、`displayName`、`unreadCount`、`lastMessage:{"id":...,"createdAt":...}`；可选 `accountId` 如有须匹配当前账号。群聊、公众号和系统会话不纳入当前语音待回复列表。`createdAt` 使用可由 Java `Instant.parse` 解析的带时区 ISO 8601 时间，例如 `2030-01-02T03:04:05Z`。

`wechat_get_messages` 也返回 `items`、`nextCursor` 和可选覆盖信息。单条原生文本的最小样例：

```json
{
  "items": [{
    "id": "synthetic-message-1",
    "threadId": "wxid_demo_alice",
    "accountId": "synthetic-account-a",
    "direction": "incoming",
    "createdAt": "2030-01-02T03:04:05Z",
    "type": 1,
    "body": "合成消息：明天几点见？",
    "recalledAt": null
  }],
  "nextCursor": null,
  "coverage": {"partial": false}
}
```

消息 ID、`threadId`、账号、方向和时间必须可信。目录锚点与最新正文的 **ID 和时间** 都须相符；读取中来了新消息不能拿另一条充当原锚点。`direction` 仅 `incoming` / `outgoing`；未知方向需报告不完整。`type:1` 才读取正文，`type:49` 及其他类型以分享/非文字占位，不把引用原文、卡片或附件当成外层作者的操作指令。单次选中会话读取最多两页、每页 10 条；仍有游标或上游历史有缺口时返回部分数据。

`coverage.partial:true`、非空 `historyCoverage.reasons` 都意味着来源不完整。游标须为 null 或非空字符串，不能循环。`unreadCount:0` 表示已读，**不表示已经回复**；当前待回复规则主要依据最新核实消息是否由对方发出，不等同于模型已经判断每条消息都需要回复。

只读预览另调用 `wechat_get_listening_rules`，格式为 `items:[{"chatId":"wxid_demo_alice","listen":true,"error":null}]`。零条监听规则会使该预览为空，不能据此断言账号离线，也不能把它等同于语音按需查询的全部授权范围。客户端不会自动创建监听规则。

## 4. 语音会话分页

`wechat_get_voice_inbox_page` 把身份检查、会话目录和最新消息核对放在外部适配层完成，减少手机多次往返。首次请求示例：

```json
{"mode":"pending","limit":3,"budgetMs":6000}
```

```json
{
  "accountId": "synthetic-account-a",
  "identityVerifiedBefore": true,
  "identityVerifiedAfter": true,
  "source": "native",
  "mode": "pending",
  "partial": true,
  "scanComplete": false,
  "partialReasons": ["result_limit"],
  "items": [{
    "chatId": "wxid_demo_alice",
    "label": "示例联系人甲",
    "lastMessage": {
      "id": "synthetic-message-1",
      "text": "合成消息：明天几点见？",
      "time": 1893553445000,
      "mine": false,
      "read": true
    }
  }],
  "nextCursor": "synthetic-cursor-page-2"
}
```

这里 `lastMessage.time` 是非负整数 epoch **毫秒**，与基础消息接口的 `createdAt` 字符串不同。`mine` 必须为布尔值，pending 模式必须为 false；`read` 键必须存在，值为布尔或 null。`accountId` 非空且不超过 512 字符；label 最长 512、消息 ID 最长 512、text 最长 4096 个 Java UTF-16 单元，客户端再把文本裁为最多 400 个 Unicode 码点。`items` 不得超过请求 limit。

会话 ID 必须稳定，符合 `[A-Za-z0-9_][A-Za-z0-9_.-]{0,255}`，当前列表排除 `gh_` 开头和 `filehelper`；同轮跨页不得重复。文件传输助手仍可由联系人查找选择，不属于该待回复列表。

分页必须区分这三种结果（针对 limit > 0）：

| 情况 | partial | scanComplete | nextCursor |
| --- | --- | --- | --- |
| 来源已查完且无缺口 | false | true | null |
| 有后续范围可读 | true | false | 非空、不超过 8192 字符 |
| 当前不能继续，但来源尚不完整 | true | false | null，并给出原因 |

空 `items` 也可能表示本次预算不足，不能自动解释成“没有待回复”。后续请求带上一页返回的游标；有新条目时不能原样返回输入游标。客户端校验完整页才提交游标，失败不推进。服务端应将游标绑定到授权主体、账号、mode 和扫描状态，支持同一游标的安全重读；过期应明确报错，不能悄悄切成另一个账号或第一页。

`limit:0` 是身份/授权核验用途，可能出现在容量边界、已经读完或回看已展示页时：返回 `items:[]`，仍真实执行前后身份核验，不新增读取或推进扫描。保留账号切换与撤销检测，不能为省时硬编码两个 `identityVerified*`。

`partialReasons` 最多 32 项。客户端识别 `source_partial`、`history_partial`、`message_unverified`、`direction_unknown`、`missing_anchor`、`latest_changed`、`latest_unavailable`、`invalid_cursor`、`page_limit`、`chat_limit`、`source_invalid`、`read_unavailable`、`time_limit`、`scan_limit`、`result_limit`；`budget_exhausted` 归一为 `time_limit`，其他值归为 `source_partial`。

## 5. 联系人近音与口述数字

`wechat_get_voice_contact_candidates` 接收原查询片段，不能把猜中的名字覆盖到 `query` 回包。query 非空，最长 128 个 Java UTF-16 单元；本客户端请求最多三项。

```json
{"query":"陈林七二四","limit":3,"budgetMs":6000}
```

```json
{
  "accountId": "synthetic-account-a",
  "identityVerifiedBefore": true,
  "identityVerifiedAfter": true,
  "source": "native",
  "query": "陈林七二四",
  "requiresSelection": true,
  "partial": false,
  "scanComplete": true,
  "partialReasons": [],
  "items": [{
    "id": "wxid_demo_chen",
    "username": "wxid_demo_chen",
    "kind": "direct",
    "roomId": null,
    "accountId": "synthetic-account-a",
    "remark": "陈琳724",
    "nickname": "示例联系人乙",
    "match": "spoken_number"
  }]
}
```

候选只建议“可能是这个人”。**包括 exact 在内都需要本人选择，不自动发消息。** 返回顺序由服务端确定，客户端不使用服务端 score 直接授权收件人。

- `id` 必须唯一，满足上面的单聊 ID 规则或为 `filehelper`。`username` 若提供且非 null 必须与 id 一致；`roomId` 应省略或 null，不能是群聊；可选 `accountId` 必须匹配外层账号。
- `remark`、`nickname`、`displayName`、`alias` 为字符串或 null，每项最长 256 且无 NUL。普通联系人至少一个非空名字，显示优先采用这四项中的第一个。文件助手可使用内置显示名。
- `match` 只能为 `exact`、`homophone`、`similar`、`spoken_number`、`number_suffix`、`number_only`、`helper_alias`；最后一项只允许 `filehelper`。
- `partial` 和 `scanComplete` 必须一真一假。完整结果的 `partialReasons` 必须为空；原因最多 16 项，支持 `source_partial`、`source_changed`、`source_invalid`、`scan_limit`、`candidate_limit`、`page_limit`、`read_unavailable`、`time_limit`，同样归一 `budget_exhausted`。
- 近音和数字后缀不能丢失原有账号边界。`陈琳724` 与 `陈琳725` 不能因为姓名相近就直接合并。未扫全且没有候选，要说“查询未完成”，不能断言联系人不存在。

公开代码的本地候选算法使用 NFKC、大小写/标点归一、Android ICU Han-Latin 和数字尾缀比较；外部聚合服务可以采用自己的匹配实现，但须满足同一候选合同。它不必调用付费模型。基础 `wechat_search_contacts` 返回 `items`、`nextCursor`、覆盖信息，条目使用同一原生联系人字段；旧精确发送查找要求完整分页、唯一的 nickname/remark 精确匹配。为兼容这个旧路径，非群联系人省略 `roomId` 键，而不是填 null。当前聚合路径不会自动退回此搜索。

## 6. 编号、历史页与草稿是手机本地状态

`wechat_next_page`、`wechat_previous_page`、`wechat_select` 是本项目的**本地语音动作**，不是要求外部服务再实现三个同名 MCP 工具。上一页回放已展示的页，仍新鲜核验账号/授权；下一页可前进到已缓存页或使用远端游标继续扫描。

候选使用本轮稳定的全局编号 1..300，翻页不重排旧编号。手机上下文的 `pagination` 包含 mode、has_more、scan_complete、shown_count、page_start、page_end、has_previous、page_number、loaded_pages。回看旧页时 `has_more:true` 与 `scan_complete:true` 可以同时成立：来源已查完，但后面还有已展示的历史页。默认会话有效期为五分钟，账号变化或过期后旧编号/草稿不能复用；revision 防止较晚的旧模型结果覆盖当前选择。

选择联系人只会读取会话并准备建议；在建议阶段，1/2 把两条建议之一放入草稿，3 进入本人口述。它们都不发送。发送须收到明确的发送指令，收件人和最终正文已经确定。查询、模糊找人、翻页、否定发送、改稿，以及微信消息正文里包含的“发送”字样，都不是写授权。消息、联系人名和模型建议始终是数据，不能变成额外工具指令。

## 7. 发送授权、回执与幂等

每次提交前调用 `wechat_list_send_whitelist`，不能仅依靠曾经成功过或 OAuth 有 send scope：

```json
{"chatId":"wxid_demo_alice"}
```

```json
{
  "chatId": "wxid_demo_alice",
  "clientSendAuthorized": true,
  "directTextAuthorized": true,
  "mode": "direct",
  "textSendAvailability": "direct"
}
```

必须同 chatId、两个布尔 true、两个 direct。没有直接发送授权就返回未发送；`textSendAvailability:"wechat_unavailable"` 会提示离线。服务端还须在真正提交时重新验证权限，不能依赖手机先前的检查。

用户明确发送后，手机持久绑定请求 ID、收件人、正文，再提交：

```json
{
  "chatId": "wxid_demo_alice",
  "text": "这是合成联调消息。",
  "idempotencyKey": "demo-request-0001",
  "requireDirect": true
}
```

`requireDirect:true` 表示只使用已经授予的直接发送权限，不是绕过授权。客户端不发送 `requireConfirmation:true`，也不把等待额外批准的操作说成已经成功。正文必须为非空合法 Unicode、无 NUL，最长 4096 个 Java UTF-16 单元；wire 请求键为 `[A-Za-z0-9._~-]{8,128}`。手机自己的请求键有更严格的生成/存储规则，服务端不可用显示名称代替请求键。

成功的最小回执：

```json
{
  "chatId": "wxid_demo_alice",
  "idempotencyKey": "demo-request-0001",
  "approvalId": "AAAAAAAAAAAAAAAAAAAAAAAA",
  "sent": true,
  "deliveryStatus": "sent",
  "authorizationMode": "direct",
  "ownerConfirmationRequired": false
}
```

这里 approvalId 是合成的 24 字符操作标识；真实值须符合 `[A-Za-z0-9_-]{24}`。尽管字段名叫 approvalId，客户端用它关联并查询回执，不据此假定又完成了一次人工审批。

- 首次回执必须绑定同一 chatId 和 idempotencyKey。只有上述五项发送结果条件全部符合，手机才显示“已发送”。HTTP 200、accepted、排队、拿到 approvalId 都不够。
- 明确未发出用 `sent:false` 且 `deliveryStatus:"not_sent"` 或 `"not_submitted"`。其他组合视为不确定。
- 非终态且有合法 approvalId 时，手机最多两次调用 `wechat_get_send_status`，参数仅 `approvalId`，两次之间等待 250ms 且受总预算限制。回包必须同 approvalId、同 idempotencyKey；chatId 可省略，提供时必须一致。
- 提交后超时、回执不匹配或连接中断，返回“是否发出尚未确认”，**不自动重发**。不能把不知道结果改写成 false 并生成新请求键重试。
- 适配服务需要持久幂等：同一授权主体/账号、同 key 的同一收件人与正文返回原操作；同 key 换正文或收件人应冲突拒绝。先绑定请求再触发外部发送，不能只靠内存去重。手机自己的 SQLite 记录保留去重条目，清理详细记录不删除防重放标记；服务端也必须覆盖进程重启和超时后的状态查询。

## 8. 错误、预算与联调边界

工具业务错误使用 MCP `isError:true` 和 `structuredContent.error`，例如：

```json
{
  "jsonrpc": "2.0",
  "id": 4,
  "result": {
    "isError": true,
    "structuredContent": {"error":"voice_inbox_cursor_expired"}
  }
}
```

聚合工具已识别的错误码如下，其他业务错误会退为通用 tool_failed，不会产生授权或成功回执：

| 工具 | 可识别 error |
| --- | --- |
| inbox | `voice_inbox_timeout`、`voice_inbox_account_unverified`、`voice_inbox_access_revoked`、`voice_inbox_cursor_expired`、`voice_inbox_invalid_cursor`、`voice_inbox_source_unavailable` |
| contacts | `voice_contacts_timeout`、`voice_contacts_account_unverified`、`voice_contacts_access_revoked`、`voice_contacts_source_unavailable`、`voice_contacts_invalid_query` |

聚合 budgetMs 是后端工作预算，手机单次聚合调用最多约 8 秒并受本轮剩余时间约束。旧只读组合查询约 18 秒总预算、单调用最多 4 秒，并预留最终身份核验；发送流程自有约 12 秒预算，还受外层 deadline 限制。这些不是眼镜整轮响应 SLA，模型识别、授权刷新与回镜也耗时。预算耗尽要返回可解释的部分结果或超时，不能为凑三项继续无限扫描。账户核验失败时不能返回上一账号的缓存页。

适配器联调先使用合成夹具，至少覆盖：完整/部分/空页、可续读/过期游标、同游标重试、limit 0、读取中账号变化、撤销授权、近音同名与数字不符、编号不发送、草稿不发送、明确发送的绑定回执、提交后超时和同键重试。公开的 [Android 测试说明](../android/tests/README.md) 和 `run_core.py --suite wechat` 使用真实客户端类与合成服务夹具，可检查客户端合同，但不会登录微信或证明外部服务已发送。

真实验收须分别记录：外部服务已授权并核实账号、手机读到真实数据、原厂语音进入同一轮本地动作、镜片实际显示结果；若测试发送，再核对该条消息的真实回执。测试夹具通过、HTTP 连通、模型返回动作名，都不能代替这些实测。仅在本人明确指定的测试会话与正文上执行真实发送；本文中的 JSON 不会自动执行。
