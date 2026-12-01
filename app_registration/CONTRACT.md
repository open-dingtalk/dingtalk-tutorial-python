# 四语言扫码注册参考实现契约

本目录是独立示例，不是已发布的 SDK，也不依赖阿里云 OpenAPI SDK、Channel SDK 或 Stream SDK。所有线上调用必须由使用者显式运行示例发起；测试只用模拟 transport，不创建真实应用。

## 统一行为

- 固定生产地址 `https://oapi.dingtalk.com`。三个 JSON POST：`/app/registration/init`、`/app/registration/begin`、`/app/registration/poll`，无需应用凭据。
- init body：仅在提供时添加 `source`；成功取得非空 nonce、正整数 expires_in。
- begin body：nonce、mode（默认 STREAM；只允许 STREAM/HTTPS）；HTTPS 必须有合法 HTTPS outgoing_url，拒绝 URL 内用户名/密码；STREAM 禁止 outgoing_url。
- begin 可选 settings（机器人名称预填）：仅当调用方提供机器人名称时发送，值是 JSON **字符串** `"{\"defaultRobotName\":\"<名称>\"}"`，不是嵌套对象。名称必须是字符串；去掉首尾空白后为空视为未提供、不发送；trim 后按 UTF-16 码元计数超过 64 报 INVALID_OPTIONS（零请求，emoji 计 2）。settings 语义是授权页预填的名称，用户可在页面修改。settings 里只有 defaultRobotName 这一个键。
- begin 可选顶层字段 welcome_message（自定义欢迎语）：应用创建／连接完成并发布后（需要审批的链路在审批通过、版本发布后），由新机器人单聊发给创建人；服务端按弱依赖处理，发送失败不影响注册结果。仅当调用方提供时发送，值为 trim 后的文案，不放进 settings，与机器人名称互相独立。文案必须是字符串；去掉首尾空白后为空视为未提供；trim 后按 Unicode 码点计数达到 500 报 INVALID_OPTIONS（零请求，emoji 计 1）。不发送 addons 等其他字段。
- 注册成功结果包含 device code（begin 返回的 device_code，始终存在）。它是会话敏感信息：有效期内（begin 的 expires_in）用它 poll 会返回当前名称，并可能再次返回凭据；默认字符串/JSON 表示必须脱敏，不得出现在错误或示例输出中。
- 提供单独的“查询当前机器人名称”函数：用 device code 只发一次 poll（请求体仅 device_code），不 init、不 begin、不重试。SUCCESS 且 robot_name 为非空字符串 → 返回名称；缺失/null/空白 → 返回“无”；其他类型 → PROTOCOL_ERROR。响应中的其余字段（含凭据）一律丢弃。服务端 FAIL 或 EXPIRED（device code 过期后是 FAIL）→ SESSION_EXPIRED；其他状态或未知状态 → PROTOCOL_ERROR。空白 device code → INVALID_OPTIONS 零请求；已取消 → ABORTED 零请求；网络失败 → TRANSPORT_ERROR；单请求超时 → REQUEST_TIMEOUT。
- poll 的 SUCCESS 可带可选 robot_name：服务端返回的已发布、实际生效的机器人名称。键缺失、null 或纯空白 → 结果中不设置；非空字符串 → 原样设置；其他 JSON 类型 → PROTOCOL_ERROR。非 SUCCESS 响应中出现 robot_name 必须忽略。不得用预填名称、robot_code 或其他字段推导名称，名称缺失不得影响凭据交付。
- begin 响应必须含非空 device_code、user_code、verification_uri、verification_uri_complete，以及正整数 expires_in、interval。验证 URI 必须为 HTTPS 且无用户名/密码，不改写服务端链接。
- 所有接口先验证 HTTP 成功、合法 JSON 对象，再验证 errcode 是数值 0（不能把 false 当 0）。非零业务码停止；不将 errmsg、原始 body、请求内容或 transport 异常原样附入错误。
- 调用前验证必需的二维码回调及选项；已取消时不发任何请求。二维码回调只调用一次，字段为 url、verificationUri、userCode、expiresIn、expiresAt（各语言用惯用命名）。expiresIn 为本地总预算与 device TTL 中较早截止的保守剩余秒数，expiresAt 为对应的展示用 Unix 毫秒；这是有效本地验证窗口，不是服务端链接到期的权威承诺。
- 回调为同步、短时通知；异常变成 CALLBACK_ERROR。回调退出后再次检查取消和预算。Node/Python 拒绝异步回调，避免未等待 Promise/coroutine。Java/Go 回调不提供异步签名。
- 正常轮询先等待 interval 秒，再发送第一次 poll；每次请求完成后再等间隔。单会话无并发 poll。状态变化时调用状态回调，允许中间态重复和 SELECTING→CREATING。
- 中间态：WAITING、SCANNED、CREATING、SELECTING、PUBLISHING、APPROVING；终态：SUCCESS、FAIL、EXPIRED。未知状态报 PROTOCOL_ERROR。
- SUCCESS 必须有非空字符串 client_id/client_secret。agent_id/robot_code/unified_app_id 若提供必须为字符串，不从其他字段猜值，不数值化 ID。
- SUCCESS 还可带 user_id、corp_id：分别为完成授权操作的用户 staffId 和应用所属组织 corpId。若提供则必须为字符串；缺失或 JSON null 视为未提供，四语言结果中保持未设置/空值；其它类型报 PROTOCOL_ERROR。字段来自服务端，不从 device_code 或其他字段推导。它们不是密钥，可用于定位当前授权用户和组织，但不得替代权限页的操作者身份校验。
- mode 缺失只在请求 STREAM 时补 STREAM；请求 HTTPS 却缺失 mode，或返回模式与请求不一致，报 PROTOCOL_ERROR。
- SUCCESS 校验完成后才通知成功并返回结果；FAIL/EXPIRED 通知对应状态后抛专用错误。超时和取消不伪造服务端状态。
- 默认总超时两小时（有限），单请求超时 15 秒；用户可设置更短或更长总预算，但 begin 后实际截止时间取总预算与 device TTL 的较早者。内部用单调时钟，展示用墙钟。
- init 有效期保守从 init 请求发出时算；begin 的 device TTL 保守从 begin 请求发出时算。网络、回调、sleep 都消耗总预算。nonce 本地已过期不调用 begin，统一报 TIMEOUT；注册流程中 SESSION_EXPIRED 仅用于服务端明确返回 EXPIRED，名称查询函数则把 FAIL 与 EXPIRED 都归为 SESSION_EXPIRED。
- 等待、HTTP 请求均支持取消和截止时间。测试 transport 也必须遵守调用的 deadline/cancel 约定；不可中断的同步用户回调不在 SDK 强制终止范围内，必须说明。
- 首版为简洁且保守的参考实现：不自动重试任何 HTTP/业务错误，包括 poll；遇到传输错误停止。init/begin 结果不确定分别报 INIT_OUTCOME_UNKNOWN/BEGIN_OUTCOME_UNKNOWN，不自动重发或重新注册。poll 错误也不得触发 init/begin。后续可单独加入有契约依据的 poll 重试。
- 响应体有上限（建议 1 MiB），HTTP 重定向不自动跟随，避免会话码被转发。异常不附原始异常 cause/body/URL/secret。
- 若 callback 失败或本地取消/超时，不代表服务端应用创建、发布、审批已经撤销。没有服务端取消接口。
- 提供权限补充引导链接构造函数：固定 `https://open-dev.dingtalk.com/page/scope`，参数仅 `clientId` 与可选 `source`，各语言均使用标准 URL query 编码。clientId 空白报 INVALID_OPTIONS、零请求；source 为 null/未提供时省略，提供时必须是字符串并保留其值（空白字符串显式传入时可保留为空值，不代替平台推断来源）。链接只定位已有应用和来源，不携带 scope 清单、device code、密钥或操作者身份；不发起网络请求，不自动打开页面，不授予任何权限。scope 清单由页面按平台默认权限集、已授权和在途项实时计算。仅覆盖企业内部应用；操作者需登录应用所属企业，并具备应用管理员、所有者或协作者身份。
- 注册支持可选 `onScopeGrantReady` 回调：仅成功结果完整校验且原状态回调成功之后调用，参数包含 `clientId`、`source`（仅当原注册传入时提供）、`url`（scope 引导链接）。不引入任意 scopes 参数或自动授权副作用。回调异常为 CALLBACK_ERROR，注册结果不返回；注册侧 source 必须是字符串，空白仍可注册但不生成误导性链接。没有提供回调时不影响注册行为。该回调只是注册成功后的引导入口，不是“已补充权限”的凭据；宿主也可对任意已有企业内部应用直接调用链接构造函数，无需重新注册。
- 提供权限不足的接入点：老 OAPI `errcode=60011`、新 API 的 `Forbidden.AccessDenied.AccessTokenPermissionDenied`（HTTP 403）时，可在原始业务错误之外给出 scope 引导链接；不能吞掉原错误。无需在本地穷举缺项。
除在显式选择 --run 后将验证链接展示给当前个人终端用户外，示例仅输出状态、固定说明与安全错误；验证链接不可转发或采集为日志，服务端集成应替换为私有 UI。机器人名称不是密钥，示例完成时可以展示服务端返回的名称；device code 不得输出。--run 示例不自动发起注册后的名称查询，--mock 示例演示一次（用改名后的模拟名称，标注模拟）。--run 带欢迎语时提示注册成功后文案会发给创建人。Go/Python/Java 的凭据对象默认字符串表示应脱敏；Node 至少提供安全的 JSON/inspect 表示。

## 错误分类

INVALID_OPTIONS、ABORTED、TIMEOUT、REQUEST_TIMEOUT、INIT_OUTCOME_UNKNOWN、BEGIN_OUTCOME_UNKNOWN、TRANSPORT_ERROR、HTTP_ERROR、API_ERROR、PROTOCOL_ERROR、CALLBACK_ERROR、REGISTRATION_FAILED、SESSION_EXPIRED。

所有错误提供 code 与 stage（validate/init/begin/poll/callback），可选安全的 HTTP status/serverCode。不含 token、nonce、device_code、App Secret、完整验证链接、原始请求响应或底层异常。对 init/begin 的请求超时或网络结果不确定使用 OUTCOME_UNKNOWN，说明不得盲重试；显式本地取消和总超时保留 ABORTED/TIMEOUT。

## 建议离线测试

正常 STREAM，HTTPS 成功/缺地址/错误地址/模式冲突，所有中间态与三个终态，重复状态和切换，零请求的预取消与参数错误，回调异常，未知状态，非法 JSON/响应字段/errcode=false，init/begin 请求失败不重放，缺失凭据，超时及 TTL，串行 poll，错误与凭据表示脱敏，禁止重定向。

机器人名称：settings 恰为 JSON 字符串且能还原 trim 后的名称（含引号、反斜杠、换行、emoji、`<>&`）；64 个码元通过、65 个报 INVALID_OPTIONS 且零请求；空串/纯空白不发送 settings；robot_name 在 SUCCESS 时的有值/缺失/null/空白/非字符串各分支；非 SUCCESS 响应带 robot_name 时不暴露；CLI `--mock --robot-name` 输出名称且不含密钥。

欢迎语：welcome_message 是 begin 顶层字段且等于 trim 后文案、不出现在 settings 里，与机器人名称同时提供时互不干扰，特殊字符正确往返；499 个码点通过、500 个报 INVALID_OPTIONS 且零请求，499 个 emoji 通过、500 个 emoji 报错（按码点而非 UTF-16 计数）；空串/纯空白不发送；begin 返回非零 errcode → API_ERROR 且不重试。

注册后查询名称：恰好一个 poll 请求、请求体仅含 device_code、无 init/begin；SUCCESS 的有值/缺失/null/空白/非字符串各分支；FAIL 与 EXPIRED → SESSION_EXPIRED，中间态与未知状态 → PROTOCOL_ERROR；响应里的凭据不出现在返回值或错误中；空白 device code 与预取消零请求；网络失败与超时各对应错误且不重试。注册成功结果含 device code 且默认表示脱敏。CLI `--mock` 同时带名称与欢迎语时输出两者和改名后的名称，且不含密钥与 device code。

语言采用标准库、惯用命名与常用测试工具。Java 为兼容现有环境要求 Java 8+，JSON 库用固定版本 Jackson，并通过 Maven 执行测试；其他语言零第三方运行时依赖。
