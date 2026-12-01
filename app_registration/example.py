"""Explicit live registration or deterministic offline demonstration."""
import argparse
import json
import sys
import threading

from registration import (
    RegistrationError, Response, TransportCancelled, TransportTimeout,
    build_scope_grant_link, fetch_robot_name, register_app,
)


class _MockClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds, *, deadline, cancel_event):
        if not cancel_event.is_set():
            self.now += min(seconds, max(0, deadline - self.now))


MOCK_ROBOT_NAME = "MOCK 机器人"
MOCK_RENAMED_SUFFIX = "（已改名）"


class _MockTransport:
    def __init__(self, mode, clock):
        self.clock = clock
        self.robot_name = MOCK_ROBOT_NAME
        self.successes = 0
        self.responses = iter([
            dict(errcode=0, nonce="offline-nonce", expires_in=60),
            dict(errcode=0, device_code="offline-device", user_code="DEMO-CODE",
                 verification_uri="https://example.invalid/verify",
                 verification_uri_complete="https://example.invalid/verify?code=DEMO-CODE",
                 expires_in=300, interval=2),
            dict(errcode=0, status="WAITING"),
            dict(errcode=0, status="SCANNED"),
            dict(errcode=0, status="SUCCESS", mode=mode,
                 client_id="offline-client", client_secret="offline-secret"),
            # The extra poll sent by fetch_robot_name after registration.
            dict(errcode=0, status="SUCCESS", mode=mode, client_id="offline-client-again",
                 client_secret="offline-secret-again", agent_id="offline-agent",
                 robot_code="offline-robot", unified_app_id="offline-unified-app"),
        ])

    def post(self, path, payload, *, deadline, cancel_event):
        # Immediate deterministic responses: no I/O, waits or external secrets.
        if cancel_event.is_set():
            raise TransportCancelled()
        if self.clock() >= deadline:
            raise TransportTimeout()
        if path == "/app/registration/begin" and "settings" in payload:
            # The simulated server publishes the pre-filled name unchanged.
            self.robot_name = json.loads(payload["settings"])["defaultRobotName"]
        data = next(self.responses)
        if data.get("status") == "SUCCESS":
            self.successes += 1
            # Like the real server, polling a SUCCESS session again reports the
            # *current* name: here the creator renamed the robot after publishing.
            data["robot_name"] = self.robot_name + (MOCK_RENAMED_SUFFIX if self.successes > 1 else "")
        return Response(200, json.dumps(data).encode())


def main(argv=None):
    parser = argparse.ArgumentParser(description="钉钉扫码注册示例；无参只显示帮助，不访问网络。")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--mock", action="store_true", help="离线演示，不调用真实接口")
    action.add_argument("--run", action="store_true", help="显式调用线上接口，可能创建/连接应用并触发欢迎语")
    parser.add_argument("--mode", choices=("STREAM", "HTTPS"), default="STREAM")
    parser.add_argument("--outgoing-url", help="HTTPS 模式必需的 HTTPS 回调地址")
    parser.add_argument("--source", help="可选注册来源")
    parser.add_argument("--robot-name",
                        help="可选：授权页预填的机器人名称（用户可在页面上修改），最多 64 个 UTF-16 单元")
    parser.add_argument("--welcome-message",
                        help="可选：注册成功后由新机器人单聊发给创建人的打招呼文案，按 Unicode 码点最多 499 个")
    parser.add_argument("--timeout", type=float, default=7200, help="总预算秒数，默认 7200")
    args = parser.parse_args(argv)
    if not args.mock and not args.run:
        parser.print_help()
        return 0
    welcome = args.welcome_message.strip() if args.welcome_message is not None else ""
    if args.run:
        print("注意：线上流程可能创建/连接应用、由平台发送欢迎语；本地取消不撤销服务端操作。")
        if welcome:
            print("已提供自定义欢迎语：应用创建/连接成功并发布（或审批通过）后，新机器人会把这段文案单聊发给创建人。")
    else:
        print("离线演示：无网络调用，演示验证链接不可使用。")

    def show_qr(qr):
        print(f"请打开以下链接扫码确认（保密，剩余约 {qr.expires_in} 秒）：")
        print(qr.url)

    event = threading.Event()
    options = dict(mode=args.mode, outgoing_url=args.outgoing_url,
                   source=args.source, robot_name=args.robot_name,
                   welcome_message=args.welcome_message,
                   timeout=args.timeout, cancel_event=event,
                   on_status=lambda status: print(f"状态：{status}"))
    clock = None
    mock_transport = None
    if args.mock:
        clock = _MockClock()
        mock_transport = _MockTransport(args.mode, clock)
        options.update(transport=mock_transport, clock=clock,
                       wall_clock=lambda: 1700000000 + clock(), sleep=clock.sleep)
    try:
        credentials = register_app(show_qr, **options)
    except RegistrationError as error:
        print(f"注册未完成：{error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        event.set()
        print("已停止本地等待；服务端操作不一定已撤销。", file=sys.stderr)
        return 130
    # The robot name is a display name, not a secret; credentials and the device
    # code exist only in the returned object and are never printed.
    if credentials.robot_name is None:
        name_note = "服务端未返回机器人名称"
    else:
        name_note = f"机器人名称：{credentials.robot_name}" + ("（模拟数据）" if args.mock else "")
    print(f"注册完成；{name_note}。凭据和 device code 仅在返回对象中，不打印、不写盘、不自动连接消息通道。")
    if welcome:
        print(f"自定义欢迎语：{welcome}" + ("（模拟数据，未发送）" if args.mock else ""))
    if args.mock:
        scope_url = build_scope_grant_link(credentials.client_id,
                                           args.source if args.source and args.source.strip() else None)
        print("权限补充引导链接（模拟生成，未打开、未授权；仅企业内部应用）：")
        print(scope_url)
    else:
        print("如需补充权限，可在登录应用所属组织后打开权限补充引导链接；本示例未生成、未打开链接，也未授权。")
    if args.mock:
        # Read-only re-poll of the finished session, demonstrating fetch_robot_name.
        # --run never sends this extra request on its own; for a live session call
        #     fetch_robot_name(credentials.device_code)
        # while the device code is still valid (the server allows 7200 s from begin).
        try:
            current = fetch_robot_name(credentials.device_code, cancel_event=event,
                                        transport=mock_transport, clock=clock)
        except RegistrationError as error:
            print(f"再次 poll 查询当前名称未完成：{error}（模拟）", file=sys.stderr)
        else:
            current_note = "服务端未返回机器人名称" if current is None else f"当前机器人名称：{current}"
            print(f"再次 poll 查询当前名称：{current_note}（模拟数据，非服务端返回）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
