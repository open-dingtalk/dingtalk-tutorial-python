# Python 扫码注册参考实现

Python **3.10+**，只使用标准库，无安装依赖。行为契约以本仓库根目录的 `CONTRACT.md` 和本目录实现为准，不是正式 SDK。未读取外部业务数据或生产凭据；离线测试和 `--mock` 不访问真实注册接口。

## 运行环境与安装

需要 **Python 3.10 或更高版本**；`registration.py` 仅使用 Python 标准库，无需 `pip install`，也没有第三方运行时依赖。可直接把 `registration.py` 复制到调用方代码所在目录后 `import registration`，或保留本目录结构、从该目录运行示例和测试。这里的“无依赖”指注册参考实现本身，不包括使用方项目或 Channel SDK 的依赖。

本示例与 Channel SDK 是不同组件：这里的 Python 3.10+ 要求只适用于本参考实现，**不是 Channel SDK 的版本要求**。接入消息通道时，应以所用 Channel SDK 自身文档为准选择其支持的语言版本、SDK 版本和依赖，不要以本示例的运行环境替代 SDK 要求。字段和接口行为以本仓库当前实现为准。

## 运行

进入本 Python 示例目录后执行：

```sh
python3 example.py                 # 仅显示帮助，零网络请求
python3 example.py --mock          # STREAM 离线完整演示
python3 example.py --mock --robot-name 灵跃   # 演示预填机器人名称
python3 example.py --mock --robot-name 灵跃 --welcome-message 你好   # 演示欢迎语与注册后再次 poll 查询当前名称
python3 example.py --mock --mode HTTPS --outgoing-url https://example.invalid/hook
python3 -W error -m unittest -v
```

只有使用者显式执行以下命令才访问生产服务（开发本示例时未运行）：

```sh
python3 example.py --run
python3 example.py --run --robot-name 灵跃
python3 example.py --run --welcome-message 你好
python3 example.py --run --mode HTTPS --outgoing-url https://your-owned-host.example/hook
```

`--run` 会先提醒：流程可能创建/连接应用、由平台发送欢迎语；带 `--welcome-message` 时还会提示这段文案会在注册成功后由新机器人发给创建人。本示例不自行发送任何消息、不传 `addons`，也不连接消息通道：欢迎语只是随 begin 请求交给平台，由平台在时机到了时发送。只有显式提供 `--robot-name` 时，begin 请求才附带 `settings`（仅含 `defaultRobotName` 的 JSON 字符串，见下文）；只有显式提供 `--welcome-message` 时才在 begin 请求**顶层**附带 `welcome_message`（不放进 `settings`）。`--mock` 和 `--run` 互斥；另支持 `--source`、`--timeout`、`--robot-name`、`--welcome-message`（两种模式均可）。验证链接仅为展示给扫码用户而输出，属于敏感会话信息，请勿分享或采集至日志。完成时只输出“注册完成”、机器人名称和所给的欢迎语等非敏感信息（`--mock` 下标注为模拟数据；`--run` 下机器人名称只在服务端返回了时输出，否则提示未返回），不输出、保存凭据和 device code。默认 `--mock` 还会演示带模拟 clientId 的“权限补充引导链接”，并明确标注模拟生成、未打开、未授权；带非空白 `--source` 时链接保留原值。`--run` 只在成功注册后提示需要时可自行打开该入口，不生成、不自动访问链接，更不自动授权。`--mock` 在注册完成后还会用返回的 device code 调用一次 `fetch_robot_name`，演示“再次 poll 查询当前名称”（输出标注为模拟数据、非服务端返回）；`--run` 不会自动发起这次额外请求。

## 同步接口

```python
import threading
from registration import register_app, RegistrationError

cancel = threading.Event()

def show_qr(qr):
    # 在自己的 UI 中展示 qr.url，不写入日志。
    # 还可访问 verification_uri、user_code、expires_in、expires_at。
    pass

# 此调用会访问真实服务；仅在明确需要注册时调用。
# result = register_app(show_qr, cancel_event=cancel)
# result.client_id / result.client_secret：由调用方安全保管。
# 另一线程调用 cancel.set() 可停止本地等待。
```

`register_app(on_qr_code=None, *, mode="STREAM", outgoing_url=None, source=None,
robot_name=None, welcome_message=None, on_status=None, on_scope_grant_ready=None,
cancel_event=None, timeout=7200, request_timeout=15, transport=None,
clock=time.monotonic, wall_clock=time.time, sleep=...) -> Credentials`

- `on_qr_code(QRCode)` 必需且只调用一次；`on_status(str)` 可选，仅状态变化时通知。二者必须是同步、短时通知，不接受 `async def` / 异步可调用对象；同步函数返回 awaitable 也报 `CALLBACK_ERROR`。原生 coroutine 会关闭，避免未等待警告。声明为异步的回调在首个请求前即以 `INVALID_OPTIONS` 拒绝。
- `QRCode` 字段为 `url`（服务端完整验证链接）、`verification_uri`、`user_code`、`expires_in`（保守向下取整的剩余秒数）、`expires_at`（展示用 Unix 毫秒）。不改写服务端 URL；不足一秒但尚未过期时 `expires_in` 可以为 0。
- `mode` 只允许 `STREAM` / `HTTPS`。HTTPS 必须提供合法 HTTPS `outgoing_url`，拒绝用户名/密码及控制字符等；STREAM 禁止提供该字段。`source` 为可选字符串，仅提供时加入 init body。
- `robot_name` 可选字符串：授权页上**预填**的机器人名称，用户可在页面上修改，所以不等于最终生效名称。提供时先 `strip()`，去掉首尾空白后为空视为未提供；按 UTF-16 code unit 计数（emoji 等增补字符算 2，与 Java `String.length()` 一致）超过 64、非字符串或含无法编码的孤立代理项，都在首个请求前报 `INVALID_OPTIONS`（零请求）。发送时序列化为 JSON **字符串**放进 begin body，不是嵌套对象：`"settings": "{\"defaultRobotName\":\"灵跃\"}"`，引号、反斜杠、控制字符和非 ASCII 都按 JSON 转义；`settings` 里不放其他键，欢迎语是独立的顶层字段 `welcome_message`（见下一条）。
- `welcome_message` 可选字符串：自定义打招呼文案。应用创建/连接成功并发布后（或审批通过后），由新机器人单聊发给创建人。服务端把它当弱依赖：发送失败只记日志，不影响注册结果；不传则使用平台预配置文案或默认模板，是否发送不开放配置。提供时先 `strip()`，去掉首尾空白后为空视为未提供、不发送；trim 后按 **Unicode 码点**计数（Python `len()`，emoji 等增补字符算 1，注意与 `robot_name` 的 UTF-16 计数不同）必须少于 500（最多 499），否则与非字符串一样在首个请求前报 `INVALID_OPTIONS`（零请求）。发送时作为 begin body 的**顶层**字符串 `"welcome_message": "..."`，JSON 转义规则同 `settings`；与 `robot_name` 互相独立，可同时提供，也可以只提供其中一个。
- `on_scope_grant_ready(dict)` 是可选的注册后权限补充引导回调，校验和错误规则与 `on_status` 相同。仅在 SUCCESS 结果完整校验、原 SUCCESS 状态回调成功之后调用一次；参数只有 `client_id`、`url`，以及注册 `source` 非空白时的原始 `source`。`client_id` 取服务端 SUCCESS 返回值，URL 由 `build_scope_grant_link` 生成；不带 `client_secret`、`device_code` 或任何 scope 清单。注册 source 缺失或纯空白时不生成链接、不调用此回调，避免错误归因。未提供回调时行为不变。回调抛异常或返回 awaitable 时为 `CALLBACK_ERROR`，取消/超时沿用 `ABORTED` / `TIMEOUT`，这些情况下不返回已生成的成功结果，也不代表服务端操作被撤销。该回调只发引导入口，不修改权限。
- 第一次 poll 前先等待服务端 `interval`；之后从每次请求结束及状态回调返回后再等待。单会话不并发 poll，不做状态进度假设，允许 `SELECTING → CREATING`，连续重复状态不重复通知。
- 中间态：`WAITING`、`SCANNED`、`CREATING`、`SELECTING`、`PUBLISHING`、`APPROVING`。`SUCCESS` 完成凭据和模式校验后才通知并返回；`FAIL` / `EXPIRED` 通知后抛专用错误。未知状态、缺失凭据、非字符串可选 ID 报协议错误。请求 STREAM 时允许 SUCCESS 缺省 mode，HTTPS 不允许缺省。
- 返回 `Credentials(client_id, client_secret, mode, device_code, agent_id, robot_code, unified_app_id, robot_name, user_id, corp_id)`；ID 保持字符串，不猜测其他字段。`device_code` 是本次会话的会话码（begin 返回、poll 使用的那个），注册成功时始终存在，属于**敏感信息**：服务端允许在有效期内（即 begin 返回的 `expires_in`，通常为自 begin 起 7200 秒，以服务端为准）用它重复 poll，已成功的会话可能再次返回 `client_id` / `client_secret` 等凭据，所以拿到它就等于在有效期内拿到凭据，请按 `client_secret` 同等保管、不要记录或外传；它只出现在返回对象里，不进入任何错误信息。`robot_name` 只在 `SUCCESS` 时从响应的同名字段读取，含义是**已发布的、实际生效**的机器人名称：缺失、`null` 或纯空白时为 `None`（旧会话、依赖失败、机器人下线等都可能缺失），存在但不是字符串报 `PROTOCOL_ERROR`；非空时原样返回、不再 `strip`。生效名称以服务端返回为准，不要用请求的 `defaultRobotName` 推导；非 `SUCCESS` 响应里出现 `robot_name` 一律忽略。`user_id` / `corp_id` 同样只在 `SUCCESS` 时读取，分别是完成授权操作的用户 staffId 和应用所属组织 corpId：缺失或 `null` 时为 `None`，存在但不是字符串报 `PROTOCOL_ERROR`；不从 `device_code` 或其他字段推导，也不能代替权限页对操作者身份的校验。非 `SUCCESS` 响应中的这两个字段一律忽略。机器人名称、staffId 和 corpId 不是密钥，但默认 `str` / `repr` 仍统一显示 `Credentials(<redacted>)`；直接字段访问、`vars`、`dataclasses.asdict` 不会替你脱敏，勿记录它们。

## 权限补充引导链接

`build_scope_grant_link` 链接构造函数和 `register_app` 的 `on_scope_grant_ready` 成功回调均已在当前 `registration.py` 中实现，可直接按下方接口使用；具体行为以本仓库代码为准。

```python
from registration import build_scope_grant_link

# 仅构造字符串，不联网、不打开页面、不修改权限。
url = build_scope_grant_link("ding-client-id", source="optional-source")
```

`build_scope_grant_link(client_id: str, source: str | None = None) -> str` 固定生成 `https://open-dev.dingtalk.com/page/scope?...`，通过 `urllib.parse.urlencode` 对 query 做标准编码。`client_id` 必须是非空白字符串，先 `strip()` 后作为 `clientId`；非字符串或空白会报 `INVALID_OPTIONS`、`stage=validate`，零请求。`source=None` 时省略参数；其他非字符串报同样错误；字符串原样保留，包括空字符串（生成 `source=`）和空白字符串。没有 `scopes` 入参，URL 也不包含 scope 清单、密钥、device code 或操作者身份。

此入口**仅适用于企业内部应用**。打开页面的操作者需要登录应用所属组织，并具备该应用的管理员、所有者（owner）或协作者权限。页面会结合服务端配置的平台默认权限集、应用已授权项和在途项实时计算权限缺项，因此不要在 URL 中传 scope，也不要在本地穷举缺项。哪些权限免审、哪些需要审批以及审批流程均由平台处理；此函数和 `on_scope_grant_ready` 都不代表已经补充或获批权限。宿主可对任意已有企业内部应用直接构造函数，无需重新注册。

## 查询当前机器人名称

```python
from registration import fetch_robot_name

# result = register_app(show_qr)
# ...用户在开发者后台改名之后：
# current = fetch_robot_name(result.device_code)   # 只读查询，会访问真实服务
```

`fetch_robot_name(device_code, *, cancel_event=None, request_timeout=15, transport=None, clock=time.monotonic) -> str | None`

- 用途：注册完成后用户可能改名；对已成功的会话再 poll 一次，就能拿到**当前**的机器人名称（实时读取）。这是只读查询：只发一次 `POST /app/registration/poll`，请求体恰为 `{"device_code": ...}`，不 init、不 begin、不重试。只有 `request_timeout`（默认 15 秒）这一个预算，没有总预算；`cancel_event`、`transport`、`clock` 的注入契约与 `register_app` 相同。
- `status=SUCCESS`：`robot_name` 为非空字符串时原样返回（不 `strip`）；缺失、`null` 或纯空白返回 `None`（含义同 `Credentials.robot_name`）；其他 JSON 类型报 `PROTOCOL_ERROR`。响应里可能再次出现的 `client_id`、`client_secret`、`agent_id`、`robot_code`、`unified_app_id`、`mode` 等一律丢弃，既不返回也不保留。
- `status=FAIL` 或 `EXPIRED`（典型原因是 device code 已过期）→ `SESSION_EXPIRED`；`WAITING` 等中间态、未知或非字符串状态 → `PROTOCOL_ERROR`。两者的 `stage` 都是 `poll`。
- 参数错误（空白或非字符串 device code、非法 `request_timeout`、非法 `cancel_event` / `transport` / `clock`）→ `INVALID_OPTIONS`，已取消 → `ABORTED`，二者都在 `validate` 阶段、零请求。HTTP/JSON/errcode 校验与 `register_app` 的 poll 阶段共用同一段代码：非 2xx → `HTTP_ERROR`，`errcode != 0` → `API_ERROR`，非法 JSON → `PROTOCOL_ERROR`，网络失败 → `TRANSPORT_ERROR`，单请求超时 → `REQUEST_TIMEOUT`，请求中取消 → `ABORTED`；不会产生 `TIMEOUT`、`INIT_OUTCOME_UNKNOWN`、`BEGIN_OUTCOME_UNKNOWN`。
- device code 是会话敏感信息：返回值和错误对象都不包含它和任何凭据，请勿把它写进日志。

## 网络、预算和取消

固定向 `https://oapi.dingtalk.com` 发送三个 JSON POST，无需应用凭据：

1. `/app/registration/init`：可选 `source`。
2. `/app/registration/begin`：`nonce`、`mode`，HTTPS 时加 `outgoing_url`；提供 `robot_name` 时加 JSON 字符串 `settings`；提供 `welcome_message` 时加顶层字符串 `welcome_message`。
3. `/app/registration/poll`：`device_code`。同一 device code 在有效期内可以重复 poll：对已 `SUCCESS` 的会话再 poll 会返回 `status=SUCCESS`、**当前**的 `robot_name`，并可能再次带上凭据（`fetch_robot_name` 正是利用这一点，见上文）。

真实 transport 为 `HTTPSJSONTransport`：使用系统信任根和主机名校验，不读取代理环境，不允许替换生产域名，不跟随 HTTP 重定向；非 2xx 响应不读取其 body。2xx 响应最多 **1 MiB**；先验证 HTTP、UTF-8 JSON 对象，再验证数值 `errcode=0`，特别拒绝 Python 的 `False == 0` 陷阱。合法 JSON 不接受 NaN/Infinity。

**任何请求都没有自动重试**，包括 poll、HTTP 429/5xx、传输失败和业务错误。init/begin 超时或网络失败的结果可能已被服务端接受，分别报 `INIT_OUTCOME_UNKNOWN` / `BEGIN_OUTCOME_UNKNOWN`，不能盲目重发、重新注册。poll 失败不触发 init/begin。

总预算默认两小时、单请求最多 15 秒，均可设置有限正数。内部全部使用单调时钟。nonce TTL 从 init **发出前**起算，过期不再 begin；device TTL 从 begin **发出前**起算，并与总预算取较早截止。网络、回调、等待都计入总预算。墙钟只计算展示时间，不控制过期。

取消/超时机制和已知限制：

- 默认等待使用 `threading.Event.wait`，取消可唤醒。网络在一个守护线程内同步执行，调用线程至多每 **50 ms** 检查取消/截止，尽力 `socket.shutdown` 中断已有连接。每次阻塞 I/O 的 socket timeout 使用真实剩余请求预算，不额外截成 1 秒，避免健康请求过早超时；总 deadline 由监督线程覆盖，没有通过重试拼接短超时。
- Python 标准库不能可靠强杀系统 DNS 解析、某些 TLS/系统调用或线程；调用线程可以及时返回，但守护线程可能稍后才释放资源。阻塞连接返回后会再次检查取消，不继续发送 POST；已经发出的 POST 无法收回，取消与发送之间仍有不可避免的竞态。反复取消卡住的 DNS 请求可能暂留多个线程，应由调用方限制会话并发。
- 同步用户回调及注入的 transport/sleep/clock 不能被强制终止。必须短时执行或主动遵守 deadline/cancel；回调退出后会再次检查预算和取消。
- `ABORTED` / `TIMEOUT` 不伪造服务端终态。回调失败、本地取消、总超时均**不代表**服务端创建、发布、审批被撤销；没有服务端取消接口。

## 消息与卡片回调范围

使用 Channel SDK 接入运行期消息通道时，本示例只说明以下两个回调 topic：

- 机器人消息：`/v1.0/im/bot/messages/get`
- 互动卡片回调：`/v1.0/card/instances/callback`

它们是 **Channel SDK 的运行期订阅**，由使用方按所用 SDK 的接口配置和处理；扫码注册不会因为返回了凭据、设置了 `mode` 或提供了 `outgoing_url`，就自动配置完整的事件模板，也不会替使用方建立或管理消息通道。本示例未实现这些回调的运行期处理，也未宣称支持 reaction、群成员加入/退出、文档评论等事件；如需这些能力，应另行核对 Channel SDK 和平台是否支持并显式配置。

## 错误

`RegistrationError` 提供 `code`、`stage`（`validate/init/begin/poll/callback`），可选 `http_status` / 数值 `server_code`。字符串只有固定安全说明，不保留原始异常 cause/context，不包含 `errmsg`、`fail_reason`、原始请求/响应、完整链接、nonce/device code 或密钥。

错误码：`INVALID_OPTIONS`、`ABORTED`、`TIMEOUT`、`REQUEST_TIMEOUT`、`INIT_OUTCOME_UNKNOWN`、`BEGIN_OUTCOME_UNKNOWN`、`TRANSPORT_ERROR`、`HTTP_ERROR`、`API_ERROR`、`PROTOCOL_ERROR`、`CALLBACK_ERROR`、`REGISTRATION_FAILED`、`SESSION_EXPIRED`。

`REQUEST_TIMEOUT` 仅用于 poll 的单请求预算；init/begin 对应不确定结果。显式本地取消和总预算/device 截止保留 `ABORTED` / `TIMEOUT`。服务端 `EXPIRED` 为 `SESSION_EXPIRED`；本地 nonce 过期不发送 begin，报 `TIMEOUT`。

`fetch_robot_name` 只使用 `validate` / `poll` 两个 stage：它没有总预算，所以不会报 `TIMEOUT`；也不会报 `INIT_OUTCOME_UNKNOWN` / `BEGIN_OUTCOME_UNKNOWN` / `REGISTRATION_FAILED`。服务端对过期会话返回的 `FAIL` 和 `EXPIRED` 都映射为 `SESSION_EXPIRED`。

## 离线依赖注入与测试

`test_registration.py` 中 `Clock` / `ScriptTransport` 展示完整虚拟时钟用法。注入契约：

```python
# clock() -> 单调秒数；wall_clock() -> Unix 秒数
# transport.post(path, payload, *, deadline, cancel_event) -> Response(status, body: bytes)
# sleep(seconds, *, deadline, cancel_event) -> None
```

`deadline` 是与注入 `clock` 同一时间域的**绝对**截止时间。transport 一次只发送一个请求，必须自行遵守 deadline/cancel、不得重试，抛 `TransportCancelled`、`TransportTimeout`（或 `TimeoutError`）或普通传输异常。注册函数会在调用返回后复核预算/取消并安全包装异常，但不会另起线程强杀自定义 transport。自定义 sleep 必须遵守 deadline/cancel；返回过早时会继续等待，不提前 poll。

测试覆盖 STREAM/HTTPS、所有中间与终态、模式及响应校验、重复状态、首轮等待与串行请求、取消/超时/TTL、二维码与状态回调及 awaitable 拒绝、无重试和不确定结果、凭据/错误/cause 脱敏、机器人名称（`settings` JSON 字符串往返与 UTF-16 长度边界、`robot_name` 解析/忽略/类型校验、CLI 打印名称但不打印密钥）、SUCCESS 的 `user_id` / `corp_id`（字符串返回、缺失/null、类型校验、非 SUCCESS 忽略、名称查询丢弃）、欢迎语（顶层字段往返、按码点计数的 499/500 边界、空白/类型校验、begin 业务错误不重试）、`Credentials.device_code` 的携带与脱敏、scope 链接的精确 query 编码和参数校验、注册后 scope 回调的参数/顺序/空白 source/异常分类、CLI 模拟链接与线上提示、`fetch_robot_name`（恰一次 poll 与精确请求体、各状态分支、凭据丢弃、零请求与错误分类、无重试）、CLI 输出欢迎语和改名后的名称但不打印密钥或 device code、真实 transport 的 TLS/POST 配置、禁止重定向、响应上限、socket shutdown 和不可中断 DNS 的收尾行为。HTTP 测试替换底层连接，不产生真实 DNS 或网络请求。

## 验证范围

- **离线**：自动化测试与 `--mock` 全部通过，不访问真实接口。
- **线上冒烟（2026-11-27，未扫码）**：直接调用本实现，用真实网络走通了 init、带机器人名称与欢迎语的 begin、首次 poll 返回 `WAITING`，随后取消；没有创建应用，也没有发送欢迎语。线上返回的验证链接为 HTTPS，域名 `open-dev.dingtalk.com`，带预填的 `robotName` 参数。
- **真实注册（2026-11-27，Node.js 实现，连接已有应用）**：用户扫码并选择连接一个已有应用后，状态依次为 `WAITING → SCANNED → SUCCESS`；`SUCCESS` 响应里的凭据、`mode`、各项 ID 和 `robot_name` 被正确解析，`robot_name` 是该已有机器人的生效名称而不是预填名称；注册后用 device code 查询当前名称，返回的也是这个名称。其余三种语言没有各自再做真实注册。
- **未实测**：新建应用这条路径（`CREATING`、`PUBLISHING` 等状态，以及预填名称成为新机器人的名称）、`welcome_message` 的实际发送效果、device code 过期后的真实表现、HTTPS 模式的 begin，以及请求在途时被中断的取消。
