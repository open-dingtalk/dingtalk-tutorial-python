"""Offline contract tests; no real DNS, TLS or registration requests."""
import contextlib
import dataclasses
import http.client
import io
import json
import threading
import time
import traceback
import unittest
from unittest.mock import patch

from registration import (
    Credentials, HTTPSJSONTransport, MAX_RESPONSE_BYTES, RegistrationError,
    Response, ResponseTooLarge, TransportCancelled, TransportFailure, TransportTimeout,
    build_scope_grant_link, fetch_robot_name, register_app,
)

SECRET = "sensitive-body-secret-nonce-device-code"
DEVICE_CODE = "device-code-private-7f3a"


def init(**changes):
    return dict(errcode=0, nonce=SECRET, expires_in=60, **changes)


def begin(**changes):
    data = dict(errcode=0, device_code=SECRET, user_code="USER-CODE",
                verification_uri="https://example.invalid/verify",
                verification_uri_complete="https://example.invalid/verify?code=private",
                expires_in=120, interval=2)
    data.update(changes)
    return data


def success(**changes):
    data = dict(errcode=0, status="SUCCESS", client_id="client-private",
                client_secret=SECRET)
    data.update(changes)
    return data


class Clock:
    def __init__(self):
        self.now = 100.0
        self.waits = []

    def __call__(self):
        return self.now

    def sleep(self, seconds, *, deadline, cancel_event):
        self.waits.append((seconds, deadline))
        if cancel_event.is_set():
            return
        self.now += min(seconds, max(0, deadline - self.now))


class ScriptTransport:
    def __init__(self, clock, script):
        self.clock = clock
        self.script = list(script)
        self.calls = []
        self.active = False

    def post(self, path, payload, *, deadline, cancel_event):
        assert not self.active, "concurrent HTTP request"
        self.active = True
        try:
            self.calls.append((path, dict(payload), self.clock(), deadline))
            if cancel_event.is_set():
                raise TransportCancelled()
            if self.clock() >= deadline:
                raise TransportTimeout()
            assert self.script, "unexpected request (possible retry)"
            value = self.script.pop(0)
            if callable(value):
                value = value(deadline, cancel_event)
            if isinstance(value, tuple):
                delay, value = value
                if self.clock() + delay >= deadline:
                    self.clock.now = deadline
                    raise TransportTimeout(SECRET)
                self.clock.now += delay
            if isinstance(value, Exception):
                raise value
            if isinstance(value, Response):
                return value
            return Response(200, json.dumps(value).encode())
        finally:
            self.active = False


class ScopeGrantLinkTests(unittest.TestCase):
    def test_exact_query_encoding_for_client_id_and_source(self):
        cases = [
            ("client&=#? 😀", "来源 & 空格😀#?="),
            ("中文 客户端", "中文 来源"),
            ("a&b", "x&y"),
            ("a b", "x y"),
            ("😀", "🚀"),
            ("a#b", "x#y"),
            ("a?b", "x?y"),
            ("a=b", "x=y"),
        ]
        from urllib.parse import urlencode
        for client_id, source in cases:
            with self.subTest(client_id=client_id, source=source):
                expected = ("https://open-dev.dingtalk.com/page/scope?"
                            + urlencode([("clientId", client_id), ("source", source)]))
                self.assertEqual(build_scope_grant_link("  " + client_id + "  ", source), expected)

    def test_absent_and_empty_source(self):
        base = "https://open-dev.dingtalk.com/page/scope?clientId=client-1"
        self.assertEqual(build_scope_grant_link(" client-1 "), base)
        self.assertEqual(build_scope_grant_link("client-1", ""), base + "&source=")
        self.assertEqual(build_scope_grant_link("client-1", "  "), base + "&source=++")

    def test_invalid_arguments_raise_safe_error_without_network(self):
        for client_id in [None, 1, True, b"client", [], {}, "", "  ", "\t\n", "　"]:
            with self.subTest(client_id=type(client_id).__name__):
                with patch("registration.HTTPSJSONTransport.post") as post, \
                        self.assertRaises(RegistrationError) as caught:
                    build_scope_grant_link(client_id)
                self.assertEqual((caught.exception.code, caught.exception.stage),
                                 ("INVALID_OPTIONS", "validate"))
                post.assert_not_called()
        for source in [1, True, b"source", [], {}, object()]:
            with self.subTest(source=type(source).__name__):
                with self.assertRaises(RegistrationError) as caught:
                    build_scope_grant_link("client-1", source)
                self.assertEqual((caught.exception.code, caught.exception.stage),
                                 ("INVALID_OPTIONS", "validate"))

    def test_link_has_no_scopes_credentials_or_device_code(self):
        link = build_scope_grant_link("client-1", "source-1")
        self.assertNotIn("scope=", link)
        self.assertNotIn("secret", link)
        self.assertNotIn("device", link)


class RegistrationTests(unittest.TestCase):
    def setup_flow(self, script=None):
        self.clock = Clock()
        self.transport = ScriptTransport(self.clock, script if script is not None else [init(), begin(), success()])
        self.qrs = []
        self.states = []

    def run_flow(self, **changes):
        options = dict(on_qr_code=self.qrs.append, on_status=self.states.append,
                       transport=self.transport, clock=self.clock,
                       wall_clock=lambda: 1700000000 + self.clock() - 100,
                       sleep=self.clock.sleep)
        options.update(changes)
        return register_app(**options)

    def error(self, code, stage=None, **changes):
        with self.assertRaises(RegistrationError) as caught:
            self.run_flow(**changes)
        error = caught.exception
        self.assertEqual(error.code, code)
        if stage is not None:
            self.assertEqual(error.stage, stage)
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)
        self.assertNotIn(SECRET, str(error))
        self.assertNotIn(SECRET, repr(error))
        return error

    def test_stream_success_exact_payloads_and_safe_credentials(self):
        self.setup_flow()
        result = self.run_flow(source="offline-test")
        self.assertIsInstance(result, Credentials)
        self.assertEqual(result.mode, "STREAM")
        self.assertEqual(result.client_secret, SECRET)
        self.assertEqual(result.device_code, SECRET)  # begin returned SECRET as the device code
        self.assertEqual([c[:2] for c in self.transport.calls], [
            ("/app/registration/init", {"source": "offline-test"}),
            ("/app/registration/begin", {"nonce": SECRET, "mode": "STREAM"}),
            ("/app/registration/poll", {"device_code": SECRET}),
        ])
        self.assertEqual(self.transport.calls[2][2], 102)
        self.assertEqual(self.transport.calls[0][3], 115)
        self.assertEqual(self.states, ["SUCCESS"])
        self.assertEqual(len(self.qrs), 1)
        self.assertEqual(self.qrs[0].expires_in, 120)
        self.assertEqual(self.qrs[0].expires_at, 1700000120000)
        self.assertEqual(self.qrs[0].url, begin()["verification_uri_complete"])
        for rendered in (str(result), repr(result), repr(self.qrs[0])):
            for private in (SECRET, "client-private", "USER-CODE", "code=private"):
                self.assertNotIn(private, rendered)

    def test_https_success_preserves_string_ids(self):
        self.setup_flow([init(), begin(), success(mode="HTTPS", agent_id="0001",
                                                  robot_code="0002", unified_app_id="0003")])
        result = self.run_flow(mode="HTTPS", outgoing_url="https://example.invalid/hook?a=1")
        self.assertEqual(result.agent_id, "0001")
        self.assertEqual(result.robot_code, "0002")
        self.assertEqual(result.unified_app_id, "0003")
        self.assertEqual(self.transport.calls[1][1]["outgoing_url"], "https://example.invalid/hook?a=1")
        self.assertEqual(self.transport.calls[0][1], {})

    def test_invalid_options_zero_requests(self):
        async def async_callback(_value):
            pass

        class AsyncCallable:
            async def __call__(self, _value):
                pass

        cases = [dict(on_qr_code=None), dict(on_qr_code=async_callback),
                 dict(on_qr_code=AsyncCallable()), dict(on_status=async_callback),
                 dict(on_status=5), dict(on_scope_grant_ready=async_callback),
                 dict(on_scope_grant_ready=AsyncCallable()), dict(on_scope_grant_ready=5),
                 dict(mode="stream"), dict(mode=True),
                 dict(mode="HTTPS"), dict(mode="STREAM", outgoing_url=""),
                 dict(source=3), dict(timeout=0), dict(timeout=True),
                 dict(timeout=float("nan")), dict(timeout=float("inf")),
                 dict(timeout=10 ** 10000), dict(request_timeout=-1),
                 dict(cancel_event="event"), dict(sleep=None), dict(clock=None),
                 dict(transport=object())]
        bad_urls = ["http://example.invalid", "https://user:pass@example.invalid", "https://user@example.invalid",
                    "https://", "https://example.invalid:bad", "https://example.invalid:0",
                    "https://example.invalid:65536", "https://exa\\mple.invalid", "\nhttps://example.invalid",
                    "https://example.invalid/space here", "https://example.invalid/\x00", "https://[oops"]
        cases.extend(dict(mode="HTTPS", outgoing_url=url) for url in bad_urls)
        for options in cases:
            with self.subTest(options=list(options)):
                self.setup_flow()
                self.error("INVALID_OPTIONS", "validate", **options)
                self.assertEqual(self.transport.calls, [])

    def test_pre_cancel_zero_requests(self):
        self.setup_flow()
        event = threading.Event()
        event.set()
        self.error("ABORTED", "validate", cancel_event=event)
        self.assertEqual(self.transport.calls, [])

    def test_all_states_repetition_and_backward_transition(self):
        states = ["WAITING", "WAITING", "SCANNED", "CREATING", "SELECTING", "CREATING", "PUBLISHING", "APPROVING"]
        self.setup_flow([init(), begin()] + [dict(errcode=0, status=s) for s in states] + [success()])
        self.run_flow()
        self.assertEqual(self.states, ["WAITING", "SCANNED", "CREATING", "SELECTING", "CREATING", "PUBLISHING", "APPROVING", "SUCCESS"])
        self.assertEqual(len(self.qrs), 1)
        self.assertEqual([c[2] for c in self.transport.calls[2:]], list(range(102, 119, 2)))

    def test_server_terminal_errors_notify_first(self):
        for status, code in [("FAIL", "REGISTRATION_FAILED"), ("EXPIRED", "SESSION_EXPIRED")]:
            with self.subTest(status=status):
                self.setup_flow([init(), begin(), dict(errcode=0, status=status, fail_reason=SECRET, errmsg=SECRET)])
                self.error(code, "poll")
                self.assertEqual(self.states, [status])

    def test_unknown_status(self):
        for status in ["NEW_STATE", None, 1, [], {}]:
            with self.subTest(status=status):
                self.setup_flow([init(), begin(), dict(errcode=0, status=status)])
                self.error("PROTOCOL_ERROR", "poll")
                self.assertEqual(self.states, [])

    def test_success_requires_credentials_mode_and_string_ids_before_notification(self):
        changes = [dict(client_id=""), dict(client_secret=None), dict(client_secret=3),
                   dict(mode="HTTPS"), dict(mode=None), dict(agent_id=123),
                   dict(robot_code=None), dict(unified_app_id=True)]
        for change in changes:
            with self.subTest(change=change):
                self.setup_flow([init(), begin(), success(**change)])
                self.error("PROTOCOL_ERROR", "poll")
                self.assertEqual(self.states, [])
        self.setup_flow([init(), begin(), success()])
        self.error("PROTOCOL_ERROR", "poll", mode="HTTPS", outgoing_url="https://example.invalid")

    def test_http_api_and_json_errors_each_stage_without_retry(self):
        bad = [
            (Response(302, SECRET.encode()), "HTTP_ERROR"),
            (Response(500, SECRET.encode()), "HTTP_ERROR"),
            (Response(200, b"not json " + SECRET.encode()), "PROTOCOL_ERROR"),
            (Response(200, b"[]"), "PROTOCOL_ERROR"),
            (Response(200, b"null"), "PROTOCOL_ERROR"),
            (Response(200, b"\xff"), "PROTOCOL_ERROR"),
            (Response(200, b'{"errcode":NaN}'), "PROTOCOL_ERROR"),
            (dict(errcode=False, errmsg=SECRET), "PROTOCOL_ERROR"),
            (dict(errcode=True), "PROTOCOL_ERROR"),
            (dict(errcode="0"), "PROTOCOL_ERROR"),
            (dict(errcode=None), "PROTOCOL_ERROR"),
            ({}, "PROTOCOL_ERROR"),
            (dict(errcode=123, errmsg=SECRET), "API_ERROR"),
            (Response(200, b" " * (MAX_RESPONSE_BYTES + 1)), "PROTOCOL_ERROR"),
        ]
        for stage, prefix in [("init", []), ("begin", [init()]), ("poll", [init(), begin()])]:
            for value, code in bad:
                with self.subTest(stage=stage, code=code, value_type=type(value).__name__):
                    self.setup_flow(prefix + [value])
                    error = self.error(code, stage)
                    self.assertEqual(len(self.transport.calls), len(prefix) + 1)
                    self.assertNotIn(SECRET, "".join(traceback.format_exception(error)))
                    if code == "API_ERROR":
                        self.assertEqual(error.server_code, 123)

    def test_numeric_float_zero_is_success(self):
        data = init()
        data["errcode"] = 0.0
        self.setup_flow([data, begin(), success()])
        self.run_flow()

    def test_invalid_init_fields(self):
        for change in [dict(nonce=""), dict(nonce=3), dict(expires_in=0), dict(expires_in=True), dict(expires_in=1.5)]:
            with self.subTest(change=change):
                data = init()
                data.update(change)
                self.setup_flow([data])
                self.error("PROTOCOL_ERROR", "init")
                self.assertEqual(len(self.transport.calls), 1)

    def test_invalid_begin_fields(self):
        changes = [dict(device_code=""), dict(user_code=False), dict(interval=0),
                   dict(interval=True), dict(expires_in=1.5), dict(expires_in=-1),
                   dict(verification_uri="http://example.invalid"),
                   dict(verification_uri_complete="https://user:pass@example.invalid")]
        for key in begin():
            if key != "errcode":
                data = begin()
                del data[key]
                self.setup_flow([init(), data])
                self.error("PROTOCOL_ERROR", "begin")
        for change in changes:
            with self.subTest(change=change):
                self.setup_flow([init(), begin(**change)])
                self.error("PROTOCOL_ERROR", "begin")
                self.assertEqual(self.qrs, [])

    def test_callback_exceptions_and_returned_awaitable_are_sanitized(self):
        def broken(_value):
            raise ValueError(SECRET)

        async def coroutine():
            pass

        for options in [dict(on_qr_code=broken), dict(on_status=broken),
                        dict(on_qr_code=lambda _: coroutine()), dict(on_status=lambda _: coroutine())]:
            with self.subTest(callback=list(options)):
                self.setup_flow()
                self.error("CALLBACK_ERROR", "callback", **options)
        self.assertEqual(self.states, [])

    def test_qr_callback_cancellation_and_budget_consumption(self):
        event = threading.Event()
        self.setup_flow()
        self.error("ABORTED", "callback", on_qr_code=lambda _: event.set(), cancel_event=event)
        self.assertEqual(len(self.transport.calls), 2)
        self.setup_flow()
        self.error("TIMEOUT", "callback", on_qr_code=lambda _: setattr(self.clock, "now", 105), timeout=5)
        self.assertEqual(len(self.transport.calls), 2)

    def test_success_callback_must_recheck_cancellation(self):
        event = threading.Event()
        self.setup_flow()
        self.error("ABORTED", "callback", on_status=lambda _: event.set(), cancel_event=event)

    def test_cancel_wait_no_poll_or_fake_status(self):
        event = threading.Event()
        self.setup_flow()
        def cancel_sleep(seconds, *, deadline, cancel_event):
            cancel_event.set()
        self.error("ABORTED", "poll", sleep=cancel_sleep, cancel_event=event)
        self.assertEqual(len(self.transport.calls), 2)
        self.assertEqual(self.states, [])

    def test_timeout_wait_device_ttl_and_total_budget(self):
        for total, ttl in [(1, 120), (7200, 1)]:
            with self.subTest(total=total, ttl=ttl):
                self.setup_flow([init(), begin(expires_in=ttl)])
                self.error("TIMEOUT", "poll", timeout=total)
                self.assertEqual(len(self.transport.calls), 2)
                self.assertEqual(self.qrs[0].expires_in, 1)
                self.assertEqual(self.states, [])

    def test_expired_nonce_never_begins(self):
        data = init()
        data["expires_in"] = 1
        self.setup_flow([(1.5, data)])
        self.error("TIMEOUT", "begin")
        self.assertEqual(len(self.transport.calls), 1)

    def test_begin_ttl_includes_network_time_and_qr_is_conservative(self):
        self.setup_flow([init(), (2.25, begin(expires_in=10)), success()])
        self.run_flow()
        self.assertEqual(self.qrs[0].expires_in, 7)
        self.assertEqual(self.qrs[0].expires_at, 1700000010000)
        self.assertEqual(self.transport.calls[2][3], 110)
        self.setup_flow([init(), (2, begin(expires_in=1))])
        self.error("TIMEOUT", "begin")
        self.assertEqual(self.qrs, [])

    def test_each_request_finishes_before_next_interval_begins(self):
        self.setup_flow([init(), begin(), (1, dict(errcode=0, status="WAITING")), success()])
        self.run_flow()
        self.assertEqual([c[2] for c in self.transport.calls[2:]], [102, 105])

    def test_network_failure_and_request_timeout_no_retry_any_stage(self):
        for stage, prefix, network_code, timeout_code in [
            ("init", [], "INIT_OUTCOME_UNKNOWN", "INIT_OUTCOME_UNKNOWN"),
            ("begin", [init()], "BEGIN_OUTCOME_UNKNOWN", "BEGIN_OUTCOME_UNKNOWN"),
            ("poll", [init(), begin()], "TRANSPORT_ERROR", "REQUEST_TIMEOUT"),
        ]:
            for exception, code in [(OSError(SECRET), network_code), (TimeoutError(SECRET), timeout_code),
                                    (TransportTimeout(SECRET), timeout_code)]:
                with self.subTest(stage=stage, code=code):
                    self.setup_flow(prefix + [exception])
                    self.error(code, stage)
                    self.assertEqual(len(self.transport.calls), len(prefix) + 1)

    def test_total_timeout_and_explicit_cancel_override_outcome_unknown(self):
        for stage, prefix in [("init", []), ("begin", [init()]), ("poll", [init(), begin()])]:
            with self.subTest(stage=stage):
                self.setup_flow(prefix + [(20, success())])
                self.error("TIMEOUT", stage, timeout=3)
                self.setup_flow()
                def cancelled(deadline, event):
                    event.set()
                    return OSError(SECRET)
                self.transport.script = prefix + [cancelled]
                self.error("ABORTED", stage)

    def test_missing_required_callback_is_invalid_options(self):
        self.setup_flow()
        with self.assertRaises(RegistrationError) as caught:
            register_app(transport=self.transport)
        self.assertEqual(caught.exception.code, "INVALID_OPTIONS")
        self.assertEqual(self.transport.calls, [])

    def test_default_budget_is_finite_and_larger_override_is_respected(self):
        for options, expected in [({}, 7200), ({"timeout": 9000}, 9000)]:
            with self.subTest(options=options):
                self.setup_flow([init(), begin(expires_in=10000, interval=10000)])
                self.error("TIMEOUT", "poll", **options)
                self.assertEqual(self.qrs[0].expires_in, expected)
                self.assertEqual(len(self.transport.calls), 2)

    def test_huge_integer_ttls_and_intervals_do_not_overflow(self):
        data = init()
        data["expires_in"] = 10 ** 400
        self.setup_flow([data, begin(expires_in=10 ** 400, interval=10 ** 400)])
        self.error("TIMEOUT", "poll", timeout=3)
        self.assertEqual(self.qrs[0].expires_in, 3)
        self.assertEqual(len(self.transport.calls), 2)

    def test_spurious_sleep_return_does_not_poll_early(self):
        self.setup_flow()
        count = 0
        def early_sleep(seconds, *, deadline, cancel_event):
            nonlocal count
            count += 1
            if count > 1:
                self.clock.sleep(seconds, deadline=deadline, cancel_event=cancel_event)
        self.run_flow(sleep=early_sleep)
        self.assertEqual(count, 2)
        self.assertEqual(self.transport.calls[2][2], 102)

    def test_custom_awaitable_callback_is_rejected(self):
        class Awaitable:
            def __await__(self):
                yield
        self.setup_flow()
        self.error("CALLBACK_ERROR", "callback", on_qr_code=lambda _: Awaitable())
        self.assertEqual(len(self.transport.calls), 2)

    def test_default_traceback_and_exception_references_do_not_leak(self):
        def callback_failure(_):
            raise ValueError(SECRET)
        cases = [([OSError(SECRET)], {}),
                 ([init(), begin()], {"on_qr_code": callback_failure}),
                 ([Response(200, SECRET.encode())], {})]
        for script, options in cases:
            self.setup_flow(script)
            try:
                self.run_flow(**options)
            except RegistrationError as error:
                self.assertIsNone(error.__cause__)
                self.assertIsNone(error.__context__)
                self.assertNotIn(SECRET, "".join(traceback.format_exception(error)))
                self.assertNotIn(SECRET, str(vars(error)))
            else:
                self.fail("expected safe error")

    def test_sleep_and_callbacks_consume_budget(self):
        self.setup_flow([init(), begin(), dict(errcode=0, status="WAITING")])
        self.error("TIMEOUT", "callback", timeout=4,
                   on_status=lambda _: setattr(self.clock, "now", 104))
        self.assertEqual(len(self.transport.calls), 3)

    # robot_name: request side (begin body) and response side (poll SUCCESS).

    def test_robot_name_is_sent_as_json_string_settings(self):
        self.setup_flow([init(), begin(), success(robot_name="灵跃")])
        self.run_flow(robot_name="  灵跃  ")
        self.assertEqual([c[:2] for c in self.transport.calls], [
            ("/app/registration/init", {}),
            ("/app/registration/begin", {"nonce": SECRET, "mode": "STREAM",
                                         "settings": '{"defaultRobotName":"\\u7075\\u8dc3"}'}),
            ("/app/registration/poll", {"device_code": SECRET}),
        ])
        settings = self.transport.calls[1][1]["settings"]
        self.assertIsInstance(settings, str)  # a JSON string, not a nested object
        self.assertEqual(json.loads(settings), {"defaultRobotName": "灵跃"})
        self.setup_flow([init(), begin(), success(mode="HTTPS", robot_name="灵跃")])
        self.run_flow(mode="HTTPS", outgoing_url="https://example.invalid/hook", robot_name="灵跃")
        body = self.transport.calls[1][1]
        self.assertEqual(set(body), {"nonce", "mode", "outgoing_url", "settings"})
        self.assertEqual(body["outgoing_url"], "https://example.invalid/hook")
        self.assertEqual(json.loads(body["settings"]), {"defaultRobotName": "灵跃"})

    def test_robot_name_special_characters_round_trip(self):
        name = '  "引号"\\反斜杠\n换行\t😀 <tag>&amp;\x00\x1f\x7f  '
        self.setup_flow([init(), begin(), success()])
        self.run_flow(robot_name=name)
        settings = self.transport.calls[1][1]["settings"]
        self.assertIsInstance(settings, str)
        self.assertEqual(json.loads(settings), {"defaultRobotName": name.strip()})
        self.assertNotIn("welcome_message", settings)

    def test_robot_name_utf16_length_boundary(self):
        emoji = "😀"  # one code point, two UTF-16 units
        accepted = ["a" * 64, emoji * 32, emoji + "a" * 62, " " * 5 + "a" * 64 + "\t" * 5]
        for name in accepted:
            with self.subTest(name=name[:12], units=len(name.encode("utf-16-le")) // 2):
                self.setup_flow([init(), begin(), success()])
                self.run_flow(robot_name=name)
                self.assertEqual(json.loads(self.transport.calls[1][1]["settings"]),
                                 {"defaultRobotName": name.strip()})
        rejected = ["a" * 65, emoji * 33, emoji + "a" * 63, "a" * 32 + emoji * 16 + "b"]
        rejected.append("a" * 64 + emoji)  # 66 units after strip
        rejected.append("a\ud800b")  # lone surrogate cannot be encoded as UTF-16
        for name in rejected:
            with self.subTest(name=name[:12], units=len(name.encode("utf-16-le", "surrogatepass")) // 2):
                self.setup_flow()
                self.error("INVALID_OPTIONS", "validate", robot_name=name)
                self.assertEqual(self.transport.calls, [])

    def test_robot_name_absent_or_blank_sends_no_settings(self):
        for value in [None, "", "   ", "\t\n ", "\u3000"]:
            with self.subTest(value=value):
                self.setup_flow()
                result = self.run_flow(robot_name=value)
                self.assertEqual(self.transport.calls[1][1], {"nonce": SECRET, "mode": "STREAM"})
                self.assertIsNone(result.robot_name)

    def test_robot_name_wrong_type_is_invalid_options_with_zero_requests(self):
        for value in [123, 3.5, True, b"name", ["name"], {"defaultRobotName": "x"}, object()]:
            with self.subTest(value_type=type(value).__name__):
                self.setup_flow()
                self.error("INVALID_OPTIONS", "validate", robot_name=value)
                self.assertEqual(self.transport.calls, [])

    def test_success_robot_name_returned_as_is_or_none(self):
        names = ["灵跃", " 灵跃 ", '"引号"\\反斜杠\n😀 <tag>&amp;', "😀" * 32]
        for returned in names:
            with self.subTest(returned=returned[:12]):
                self.setup_flow([init(), begin(), success(robot_name=returned)])
                result = self.run_flow()
                self.assertEqual(result.robot_name, returned)  # not stripped, not derived
                self.assertNotIn(SECRET, str(result))
                self.assertNotIn(SECRET, repr(result))
        # Raw UTF-8 response bytes (not \uXXXX escaped) decode the same way.
        for returned in ["灵跃", "😀 助手"]:
            self.setup_flow([init(), begin(), Response(200, json.dumps(
                success(robot_name=returned), ensure_ascii=False).encode("utf-8"))])
            self.assertEqual(self.run_flow().robot_name, returned)
        for returned in [None, "", "   ", "\t\n ", "\u3000"]:
            with self.subTest(returned=returned):
                self.setup_flow([init(), begin(), success(robot_name=returned)])
                self.assertIsNone(self.run_flow().robot_name)
        self.setup_flow()  # key missing
        self.assertIsNone(self.run_flow().robot_name)
        # The effective name is whatever the server published, never the requested one.
        self.setup_flow([init(), begin(), success(robot_name="服务端生效名")])
        self.assertEqual(self.run_flow(robot_name="请求名").robot_name, "服务端生效名")
        self.setup_flow([init(), begin(), success()])
        self.assertIsNone(self.run_flow(robot_name="请求名").robot_name)

    def test_success_robot_name_wrong_type_is_protocol_error(self):
        for returned in [123, 1.5, True, False, [], {}, ["灵跃"]]:
            with self.subTest(returned=returned):
                self.setup_flow([init(), begin(), success(robot_name=returned)])
                self.error("PROTOCOL_ERROR", "poll")
                self.assertEqual(self.states, [])

    def test_robot_name_in_non_success_responses_is_ignored(self):
        marker = "NOT-THE-EFFECTIVE-NAME"
        self.setup_flow([init(), begin(), dict(errcode=0, status="WAITING", robot_name=marker), success()])
        result = self.run_flow()
        self.assertIsNone(result.robot_name)
        self.assertEqual(self.states, ["WAITING", "SUCCESS"])
        self.assertEqual([c[0].rsplit("/", 1)[1] for c in self.transport.calls],
                         ["init", "begin", "poll", "poll"])
        for status, code in [("FAIL", "REGISTRATION_FAILED"), ("EXPIRED", "SESSION_EXPIRED")]:
            with self.subTest(status=status):
                self.setup_flow([init(), begin(), dict(errcode=0, status=status, robot_name=marker)])
                error = self.error(code, "poll")
                self.assertEqual(self.states, [status])
                self.assertNotIn(marker, str(error) + repr(error) + str(vars(error)))

    # user_id / corp_id: optional SUCCESS identity context, never inferred.

    def test_success_user_and_corp_ids_returned_and_callbacks_unchanged(self):
        self.setup_flow([init(), begin(), success(user_id="staff-0001", corp_id="corp-0002")])
        grants = []
        result = self.run_flow(source="offline-test", on_scope_grant_ready=grants.append)
        self.assertEqual((result.user_id, result.corp_id), ("staff-0001", "corp-0002"))
        self.assertEqual(self.states, ["SUCCESS"])
        self.assertEqual(set(grants[0]), {"client_id", "source", "url"})
        for rendered in (str(result), repr(result)):
            self.assertNotIn("staff-0001", rendered)
            self.assertNotIn("corp-0002", rendered)

    def test_success_user_and_corp_ids_missing_or_null_are_none(self):
        cases = [{}, {"user_id": None}, {"corp_id": None},
                 {"user_id": None, "corp_id": None}]
        for values in cases:
            with self.subTest(values=values):
                self.setup_flow([init(), begin(), success(**values)])
                result = self.run_flow()
                self.assertIsNone(result.user_id)
                self.assertIsNone(result.corp_id)

    def test_success_user_and_corp_ids_wrong_type_are_protocol_error(self):
        for key in ("user_id", "corp_id"):
            for value in [123, 1.5, True, False, ["identity"], {"id": "identity"}]:
                with self.subTest(key=key, value_type=type(value).__name__):
                    self.setup_flow([init(), begin(), success(**{key: value})])
                    self.error("PROTOCOL_ERROR", "poll")
                    self.assertEqual(self.states, [])

    def test_user_and_corp_ids_in_non_success_responses_are_ignored(self):
        marker = "NOT-EXPOSED-IDENTITY"
        self.setup_flow([init(), begin(), dict(errcode=0, status="WAITING",
                                               user_id=marker, corp_id=marker), success()])
        result = self.run_flow()
        self.assertIsNone(result.user_id)
        self.assertIsNone(result.corp_id)
        for status, code in [("FAIL", "REGISTRATION_FAILED"), ("EXPIRED", "SESSION_EXPIRED")]:
            with self.subTest(status=status):
                self.setup_flow([init(), begin(), dict(errcode=0, status=status,
                                                       user_id=marker, corp_id=marker)])
                error = self.error(code, "poll")
                self.assertNotIn(marker, str(error) + repr(error) + str(vars(error)))

    # welcome_message: an independent top-level begin field, never inside settings.

    def test_welcome_message_is_sent_as_top_level_field(self):
        self.setup_flow([init(), begin(), success()])
        self.run_flow(welcome_message="  你好，欢迎使用  ")
        self.assertEqual([c[:2] for c in self.transport.calls], [
            ("/app/registration/init", {}),
            ("/app/registration/begin", {"nonce": SECRET, "mode": "STREAM", "welcome_message": "你好，欢迎使用"}),
            ("/app/registration/poll", {"device_code": SECRET}),
        ])
        # Independent of robot_name: each travels in its own place.
        self.setup_flow([init(), begin(), success(robot_name="灵跃")])
        self.run_flow(robot_name="灵跃", welcome_message="你好")
        body = self.transport.calls[1][1]
        self.assertEqual(set(body), {"nonce", "mode", "settings", "welcome_message"})
        self.assertEqual(body["welcome_message"], "你好")
        self.assertEqual(json.loads(body["settings"]), {"defaultRobotName": "灵跃"})
        self.setup_flow([init(), begin(), success(mode="HTTPS", robot_name="灵跃")])
        self.run_flow(mode="HTTPS", outgoing_url="https://example.invalid/hook",
                      robot_name="灵跃", welcome_message="你好")
        body = self.transport.calls[1][1]
        self.assertEqual(set(body), {"nonce", "mode", "outgoing_url", "settings", "welcome_message"})
        self.assertEqual(body["outgoing_url"], "https://example.invalid/hook")

    def test_welcome_message_special_characters_round_trip(self):
        text = '  "引号"\\反斜杠\n换行\t😀 <tag>&amp;\x00\x1f\x7f  '
        self.setup_flow([init(), begin(), success()])
        self.run_flow(welcome_message=text)
        body = self.transport.calls[1][1]
        self.assertEqual(body, {"nonce": SECRET, "mode": "STREAM", "welcome_message": text.strip()})

    def test_welcome_message_code_point_length_boundary(self):
        emoji = "😀"  # one code point, two UTF-16 units
        accepted = ["a" * 499, emoji * 499, emoji * 250 + "a" * 249, " " * 5 + "a" * 499 + "\t" * 5]
        for text in accepted:
            with self.subTest(points=len(text), utf16_units=len(text.encode("utf-16-le")) // 2):
                self.setup_flow([init(), begin(), success()])
                self.run_flow(welcome_message=text)
                self.assertEqual(self.transport.calls[1][1]["welcome_message"], text.strip())
        rejected = ["a" * 500, emoji * 500, emoji * 250 + "a" * 250, "a" * 499 + " " + "b",
                    "\u3000" + "a" * 500 + "\u3000"]
        for text in rejected:
            with self.subTest(points=len(text), utf16_units=len(text.encode("utf-16-le")) // 2):
                self.setup_flow()
                self.error("INVALID_OPTIONS", "validate", welcome_message=text)
                self.assertEqual(self.transport.calls, [])

    def test_welcome_message_absent_or_blank_sends_nothing(self):
        for value in [None, "", "   ", "\t\n ", "\u3000"]:
            with self.subTest(value=value):
                self.setup_flow()
                self.run_flow(welcome_message=value)
                self.assertEqual(self.transport.calls[1][1], {"nonce": SECRET, "mode": "STREAM"})

    def test_welcome_message_wrong_type_is_invalid_options_with_zero_requests(self):
        for value in [123, 3.5, True, b"hi", ["hi"], {"welcome_message": "hi"}, object()]:
            with self.subTest(value_type=type(value).__name__):
                self.setup_flow()
                self.error("INVALID_OPTIONS", "validate", welcome_message=value)
                self.assertEqual(self.transport.calls, [])

    def test_begin_api_error_with_welcome_message_is_not_retried(self):
        for extra in [{}, dict(robot_name="灵跃")]:
            with self.subTest(extra=list(extra)):
                self.setup_flow([init(), dict(errcode=123, errmsg=SECRET)])
                error = self.error("API_ERROR", "begin", welcome_message="你好", **extra)
                self.assertEqual(error.server_code, 123)
                self.assertEqual([c[0] for c in self.transport.calls],
                                 ["/app/registration/init", "/app/registration/begin"])

    # Scope guidance is a post-success callback, not a grant or credential result.

    def test_scope_callback_receives_success_client_id_url_and_original_source(self):
        self.setup_flow([init(), begin(), success(client_id=" 中文&client 😀 ")])
        grants = []
        self.run_flow(source=" 来源 & #?= ", on_scope_grant_ready=grants.append)
        self.assertEqual(grants, [{
            "client_id": " 中文&client 😀 ",
            "source": " 来源 & #?= ",
            "url": build_scope_grant_link(" 中文&client 😀 ", " 来源 & #?= "),
        }])
        self.assertEqual(set(grants[0]), {"client_id", "source", "url"})
        self.assertNotIn(SECRET, repr(grants))
        self.assertNotIn("device_code", grants[0]["url"])

    def test_scope_callback_omitted_keeps_registration_unchanged(self):
        self.setup_flow()
        result = self.run_flow(source="offline-test")
        self.assertIsInstance(result, Credentials)
        self.assertEqual(self.states, ["SUCCESS"])
        self.assertEqual(len(self.transport.calls), 3)
        self.assertEqual(self.transport.calls[0][1], {"source": "offline-test"})

    def test_blank_registration_source_never_calls_scope_callback(self):
        for source in ["", "   ", "\t\n ", "　"]:
            with self.subTest(source=source):
                self.setup_flow()
                grants = []
                result = self.run_flow(source=source, on_scope_grant_ready=grants.append)
                self.assertIsInstance(result, Credentials)
                self.assertEqual(grants, [])
                self.assertEqual(self.transport.calls[0][1], {"source": source})
        self.setup_flow()
        grants = []
        self.run_flow(on_scope_grant_ready=grants.append)
        self.assertEqual(grants, [])
        self.assertEqual(self.transport.calls[0][1], {})

    def test_scope_callback_runs_once_after_success_status(self):
        self.setup_flow([init(), begin(), dict(errcode=0, status="WAITING"), success()])
        events = []
        self.run_flow(source="test-source",
                      on_status=lambda status: events.append(("status", status)),
                      on_scope_grant_ready=lambda grant: events.append(("scope", grant)))
        self.assertEqual([event[0] for event in events], ["status", "status", "scope"])
        self.assertEqual(events[0][1], "WAITING")
        self.assertEqual(events[1][1], "SUCCESS")
        self.assertEqual(events[2][1]["client_id"], "client-private")
        self.assertEqual(len(self.transport.calls), 4)

    def test_scope_callback_not_called_before_success_or_after_failed_status_callback(self):
        self.setup_flow([init(), begin(), dict(errcode=0, status="FAIL")])
        grants = []
        self.error("REGISTRATION_FAILED", "poll", source="test", on_scope_grant_ready=grants.append)
        self.assertEqual(grants, [])
        self.setup_flow()
        grants = []
        self.error("CALLBACK_ERROR", "callback", source="test",
                   on_status=lambda _: (_ for _ in ()).throw(ValueError(SECRET)),
                   on_scope_grant_ready=grants.append)
        self.assertEqual(grants, [])

    def test_scope_callback_exception_and_returned_awaitable_are_sanitized(self):
        def broken(_grant):
            raise ValueError(SECRET)

        async def coroutine():
            pass

        for callback in [broken, lambda _: coroutine()]:
            with self.subTest(callback=callback.__name__):
                self.setup_flow()
                self.error("CALLBACK_ERROR", "callback", source="test",
                           on_scope_grant_ready=callback)
                self.assertEqual(self.states, ["SUCCESS"])

    def test_scope_callback_cancellation_and_timeout(self):
        event = threading.Event()
        self.setup_flow()
        self.error("ABORTED", "callback", source="test", cancel_event=event,
                   on_scope_grant_ready=lambda _: event.set())
        self.setup_flow()
        self.error("TIMEOUT", "callback", source="test", timeout=5,
                   on_scope_grant_ready=lambda _: setattr(self.clock, "now", 105))

    # device_code: a session secret carried by the result, redacted by default.

    def test_success_result_carries_redacted_device_code(self):
        self.setup_flow([init(), begin(device_code=DEVICE_CODE), success()])
        result = self.run_flow()
        self.assertEqual(result.device_code, DEVICE_CODE)
        self.assertEqual(self.transport.calls[2][1], {"device_code": DEVICE_CODE})
        for rendered in (str(result), repr(result)):
            self.assertNotIn(DEVICE_CODE, rendered)
            self.assertNotIn("client-private", rendered)
        self.assertEqual([f.name for f in dataclasses.fields(Credentials)],
                         ["client_id", "client_secret", "mode", "device_code",
                          "agent_id", "robot_code", "unified_app_id", "robot_name",
                          "user_id", "corp_id"])
        # Nor does it leak through errors.
        for status, code in [("FAIL", "REGISTRATION_FAILED"), ("EXPIRED", "SESSION_EXPIRED")]:
            with self.subTest(status=status):
                self.setup_flow([init(), begin(device_code=DEVICE_CODE),
                                 dict(errcode=0, status=status, fail_reason=DEVICE_CODE)])
                error = self.error(code, "poll")
                self.assertNotIn(DEVICE_CODE, str(error) + repr(error) + str(vars(error)))


class FakeSocket:
    def __init__(self):
        self.timeouts = []
        self.stopped = threading.Event()

    def settimeout(self, timeout):
        self.timeouts.append(timeout)

    def shutdown(self, how):
        self.stopped.set()


class FakeHTTPResponse:
    def __init__(self, status=200, body=b'{"errcode":0}'):
        self.status = status
        self.body = io.BytesIO(body)
        self.reads = 0
        self.closed = False
        self.length = len(body)

    def read(self, size):
        self.reads += 1
        result = self.body.read(size)
        self.length -= len(result)
        if self.length == 0:
            self.closed = True
        return result

    def isclosed(self):
        return self.closed

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, response=None):
        self.sock = FakeSocket()
        self.response = response or FakeHTTPResponse()
        self.calls = []
        self.closed = False

    def connect(self):
        self.calls.append("connect")

    def request(self, method, path, body, headers):
        self.calls.append((method, path, body, headers))

    def getresponse(self):
        return self.response

    def close(self):
        self.closed = True


class HTTPTransportTests(unittest.TestCase):
    def post(self, connection, *, deadline=None, event=None):
        with patch("registration.http.client.HTTPSConnection", return_value=connection) as constructor:
            result = HTTPSJSONTransport().post("/app/registration/init", {"source": "test"},
                deadline=deadline if deadline is not None else time.monotonic() + 2,
                cancel_event=event if event is not None else threading.Event())
        return result, constructor

    def test_fixed_verified_https_json_post(self):
        connection = FakeConnection()
        result, constructor = self.post(connection, deadline=time.monotonic() + 15)
        self.assertEqual(result.status, 200)
        self.assertEqual(constructor.call_args.args, ("oapi.dingtalk.com",))
        context = constructor.call_args.kwargs["context"]
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, 2)
        self.assertEqual(connection.calls[1][:2], ("POST", "/app/registration/init"))
        self.assertEqual(json.loads(connection.calls[1][2]), {"source": "test"})
        self.assertEqual(connection.calls[1][3]["Content-Type"], "application/json")
        self.assertTrue(all(1 < t <= 15 for t in connection.sock.timeouts))
        self.assertTrue(connection.response.closed)
        self.assertTrue(connection.closed)

    def test_redirect_is_not_followed_or_body_read(self):
        connection = FakeConnection(FakeHTTPResponse(302, SECRET.encode()))
        response, constructor = self.post(connection)
        self.assertEqual(response, Response(302, b""))
        self.assertEqual(constructor.call_count, 1)
        self.assertEqual(len(connection.calls), 2)
        self.assertEqual(connection.response.reads, 0)

    def test_begin_settings_is_embedded_as_escaped_json_string(self):
        name = '  "引号"\\反斜杠\n😀 <tag>&amp;\x00  '
        settings = json.dumps({"defaultRobotName": name.strip()}, separators=(",", ":"))
        connection = FakeConnection()
        with patch("registration.http.client.HTTPSConnection", return_value=connection) as constructor:
            HTTPSJSONTransport().post("/app/registration/begin",
                                      {"nonce": "n", "mode": "STREAM", "settings": settings},
                                      deadline=time.monotonic() + 15, cancel_event=threading.Event())
        self.assertEqual(constructor.call_args.args, ("oapi.dingtalk.com",))
        wire = connection.calls[1][2]
        self.assertIsInstance(wire, bytes)
        self.assertTrue(wire.isascii())
        body = json.loads(wire)
        self.assertEqual(set(body), {"nonce", "mode", "settings"})
        self.assertEqual(body["settings"], settings)
        self.assertEqual(json.loads(body["settings"]), {"defaultRobotName": name.strip()})
        self.assertNotIn(b"welcome_message", wire)

    def test_begin_welcome_message_is_top_level_escaped_json_string(self):
        text = '  "引号"\\反斜杠\n😀 <tag>&amp;\x00  '
        settings = json.dumps({"defaultRobotName": "灵跃"}, separators=(",", ":"))
        connection = FakeConnection()
        with patch("registration.http.client.HTTPSConnection", return_value=connection):
            HTTPSJSONTransport().post("/app/registration/begin",
                                      {"nonce": "n", "mode": "STREAM", "settings": settings,
                                       "welcome_message": text.strip()},
                                      deadline=time.monotonic() + 15, cancel_event=threading.Event())
        wire = connection.calls[1][2]
        self.assertIsInstance(wire, bytes)
        self.assertTrue(wire.isascii())
        body = json.loads(wire)
        self.assertEqual(set(body), {"nonce", "mode", "settings", "welcome_message"})
        self.assertEqual(body["welcome_message"], text.strip())  # quotes, backslash, newline, emoji, <>&
        self.assertEqual(json.loads(body["settings"]), {"defaultRobotName": "灵跃"})
        self.assertEqual(connection.calls[1][3]["Content-Type"], "application/json")

    def test_response_size_limit(self):
        connection = FakeConnection(FakeHTTPResponse(200, b"x" * (MAX_RESPONSE_BYTES + 1)))
        with self.assertRaises(ResponseTooLarge) as caught:
            self.post(connection)
        self.assertIsNone(caught.exception.__context__)
        self.assertTrue(connection.closed)
        self.assertTrue(connection.response.closed)

    def test_stdlib_response_framing_and_closed_connection(self):
        body = b'{"errcode":0}'
        wires = [
            b"HTTP/1.1 200 OK\r\nContent-Length: 13\r\nConnection: close\r\n\r\n" + body,
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nD\r\n" + body + b"\r\n0\r\n\r\n",
            b"HTTP/1.0 200 OK\r\n\r\n" + body,
        ]
        for wire in wires:
            with self.subTest(wire=wire[:30]):
                raw_socket = FakeSocket()
                raw_socket.makefile = lambda mode: io.BytesIO(wire)
                parsed = http.client.HTTPResponse(raw_socket)
                parsed.begin()
                connection = FakeConnection(parsed)
                def getresponse():
                    connection.sock = None  # stdlib detaches a closing connection
                    return parsed
                connection.getresponse = getresponse
                result, _ = self.post(connection)
                self.assertEqual(result.body, body)
                self.assertTrue(parsed.isclosed())

    def test_truncated_content_length_is_transport_failure(self):
        raw_socket = FakeSocket()
        raw_socket.makefile = lambda mode: io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\n{}")
        parsed = http.client.HTTPResponse(raw_socket)
        parsed.begin()
        with self.assertRaises(TransportFailure) as caught:
            self.post(FakeConnection(parsed))
        self.assertIsNone(caught.exception.__context__)
        self.assertTrue(parsed.isclosed())

    def test_size_limit_accepts_exact_limit(self):
        result, _ = self.post(FakeConnection(FakeHTTPResponse(200, b"x" * MAX_RESPONSE_BYTES)))
        self.assertEqual(len(result.body), MAX_RESPONSE_BYTES)

    def test_precancel_or_expired_deadline_no_connection(self):
        with patch("registration.http.client.HTTPSConnection") as constructor:
            event = threading.Event()
            event.set()
            with self.assertRaises(TransportCancelled):
                HTTPSJSONTransport().post("/app/registration/init", {}, deadline=time.monotonic() + 1, cancel_event=event)
            with self.assertRaises(TransportTimeout):
                HTTPSJSONTransport().post("/app/registration/init", {}, deadline=time.monotonic() - 1, cancel_event=threading.Event())
            constructor.assert_not_called()

    def test_cancellation_interrupts_blocked_response_with_shutdown(self):
        event = threading.Event()
        entered = threading.Event()
        connection = FakeConnection()
        def blocked_response():
            entered.set()
            connection.sock.stopped.wait(2)
            raise OSError(SECRET)
        connection.getresponse = blocked_response
        trigger = threading.Thread(target=lambda: (entered.wait(2), event.set()), daemon=True)
        trigger.start()
        started = time.monotonic()
        with self.assertRaises(TransportCancelled):
            self.post(connection, event=event)
        self.assertLess(time.monotonic() - started, 1)
        self.assertTrue(connection.sock.stopped.is_set())
        trigger.join(1)

    def test_deadline_returns_even_when_dns_cannot_be_interrupted(self):
        release = threading.Event()
        entered = threading.Event()
        finished = threading.Event()
        connection = FakeConnection()
        def blocked_connect():
            entered.set()
            release.wait(2)
        connection.connect = blocked_connect
        original_close = connection.close
        def close():
            original_close()
            finished.set()
        connection.close = close
        try:
            with self.assertRaises(TransportTimeout):
                self.post(connection, deadline=time.monotonic() + 0.15)
            self.assertTrue(entered.is_set())
        finally:
            release.set()
            self.assertTrue(finished.wait(2))
        self.assertEqual(connection.calls, [])  # No POST after cancelled DNS returns.


ECHOED = dict(client_id="client-private", client_secret=SECRET, agent_id="agent-private",
              robot_code="robot-private", unified_app_id="unified-private", mode="STREAM",
              device_code=DEVICE_CODE, user_id="staff-private", corp_id="corp-private")


class FetchRobotNameTests(unittest.TestCase):
    """fetch_robot_name: one read-only poll of a finished session."""

    def setup(self, script):
        self.clock = Clock()
        self.transport = ScriptTransport(self.clock, script)

    def fetch(self, device_code=DEVICE_CODE, **changes):
        options = dict(transport=self.transport, clock=self.clock)
        options.update(changes)
        return fetch_robot_name(device_code, **options)

    def error(self, code, stage="poll", **changes):
        with self.assertRaises(RegistrationError) as caught:
            self.fetch(**changes)
        error = caught.exception
        self.assertEqual((error.code, error.stage), (code, stage))
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)
        for private in (SECRET, DEVICE_CODE, "client-private", "staff-private", "corp-private", "NOT-A-RESULT"):
            self.assertNotIn(private, str(error) + repr(error) + str(vars(error)))
        self.assertNotIn(DEVICE_CODE, "".join(traceback.format_exception(error)))
        return error

    def test_success_returns_current_name_and_drops_credentials(self):
        names = ["灵跃", " 灵跃 ", '"引号"\\反斜杠\n😀 <tag>&amp;', "MOCK 机器人（已改名）"]

        for name in names:
            with self.subTest(name=name[:12]):
                self.setup([dict(errcode=0, status="SUCCESS", robot_name=name, **ECHOED)])
                result = self.fetch()
                self.assertEqual(result, name)  # the current name, as reported, not stripped
                for discarded in (SECRET, DEVICE_CODE, "client-private", "staff-private", "corp-private"):
                    self.assertNotIn(discarded, repr(result))
        # Raw UTF-8 response bytes (not \uXXXX escaped) decode the same way.
        self.setup([Response(200, json.dumps(dict(errcode=0, status="SUCCESS", robot_name="😀 助手", **ECHOED),
                                           ensure_ascii=False).encode("utf-8"))])
        self.assertEqual(self.fetch(), "😀 助手")

    def test_success_without_usable_name_returns_none(self):
        echoed = dict(client_id="client-private", client_secret=SECRET)
        cases = [dict(errcode=0, status="SUCCESS", **echoed),  # key missing
                 dict(errcode=0, status="SUCCESS", robot_name=None, **echoed)]
        cases += [dict(errcode=0, status="SUCCESS", robot_name=blank, **echoed)
                  for blank in ["", "   ", "\t\n ", "\u3000"]]
        for data in cases:
            with self.subTest(data=data):
                self.setup([data])
                self.assertIsNone(self.fetch())
                self.assertEqual(len(self.transport.calls), 1)

    def test_success_with_non_string_name_is_protocol_error(self):
        for name in [123, 1.5, True, False, [], {}, ["灵跃"]]:
            with self.subTest(name=name):
                self.setup([dict(errcode=0, status="SUCCESS", robot_name=name, **ECHOED)])
                self.error("PROTOCOL_ERROR")
                self.assertEqual(len(self.transport.calls), 1)

    def test_fail_and_expired_are_session_expired(self):
        for status in ["FAIL", "EXPIRED"]:
            with self.subTest(status=status):
                self.setup([dict(errcode=0, status=status, fail_reason=DEVICE_CODE, errmsg=SECRET,
                                 robot_name="NOT-A-RESULT", **ECHOED)])
                self.error("SESSION_EXPIRED")
                self.assertEqual(len(self.transport.calls), 1)

    def test_intermediate_and_unknown_states_are_protocol_error(self):
        for status in ["WAITING", "SCANNED", "CREATING", "SELECTING", "PUBLISHING", "APPROVING",
                       "NEW_STATE", "success", "", None, 1, True, [], {}]:
            with self.subTest(status=status):
                self.setup([dict(errcode=0, status=status, robot_name="NOT-A-RESULT", **ECHOED)])
                self.error("PROTOCOL_ERROR")
                self.assertEqual(len(self.transport.calls), 1)

    def test_exactly_one_poll_with_exact_body_and_no_init_or_begin(self):
        self.setup([dict(errcode=0, status="SUCCESS", robot_name="灵跃")])
        self.assertEqual(self.fetch(), "灵跃")
        self.assertEqual(self.transport.calls,
                         [("/app/registration/poll", {"device_code": DEVICE_CODE}, 100.0, 115.0)])
        self.setup([dict(errcode=0, status="EXPIRED")])
        self.error("SESSION_EXPIRED")
        self.assertEqual([c[0] for c in self.transport.calls], ["/app/registration/poll"])
        # request_timeout bounds the single request; a huge value does not overflow.
        self.setup([dict(errcode=0, status="SUCCESS", robot_name="灵跃")])
        self.assertEqual(self.fetch(request_timeout=5), "灵跃")
        self.assertEqual(self.transport.calls[0][3], 105.0)
        self.setup([dict(errcode=0, status="SUCCESS", robot_name="灵跃")])
        self.assertEqual(self.fetch(request_timeout=10 ** 300), "灵跃")
        self.assertGreater(self.transport.calls[0][3], 10 ** 299)

    def test_invalid_options_zero_requests(self):
        for device_code in ["", "   ", "\t\n ", "\u3000", None, 123, b"code", ["code"], object()]:
            label = device_code if isinstance(device_code, str) else type(device_code).__name__
            with self.subTest(device_code=label):
                self.setup([])
                self.error("INVALID_OPTIONS", "validate", device_code=device_code)
                self.assertEqual(self.transport.calls, [])
        for options in [dict(request_timeout=0), dict(request_timeout=float("inf")), dict(request_timeout=True),
                        dict(cancel_event="event"), dict(clock=None), dict(transport=object())]:
            with self.subTest(options=list(options)):
                self.setup([])
                self.error("INVALID_OPTIONS", "validate", **options)
                self.assertEqual(self.transport.calls, [])

    def test_precancelled_zero_requests(self):
        self.setup([])
        event = threading.Event()
        event.set()
        self.error("ABORTED", "validate", cancel_event=event)
        self.assertEqual(self.transport.calls, [])

    def test_network_failure_and_request_timeout_without_retry(self):
        for exception, code in [(OSError(DEVICE_CODE), "TRANSPORT_ERROR"),
                                (TransportFailure(SECRET), "TRANSPORT_ERROR"),
                                (TransportTimeout(SECRET), "REQUEST_TIMEOUT"),
                                (TimeoutError(SECRET), "REQUEST_TIMEOUT")]:
            with self.subTest(code=code, exception=type(exception).__name__):
                self.setup([exception])
                self.error(code)
                self.assertEqual(len(self.transport.calls), 1)
        self.setup([(20, dict(errcode=0, status="SUCCESS", robot_name="灵跃"))])  # beyond the 15 s budget
        self.error("REQUEST_TIMEOUT")
        self.assertEqual(self.clock.now, 115.0)
        self.assertEqual(len(self.transport.calls), 1)
        self.setup([ResponseTooLarge(SECRET)])
        self.error("PROTOCOL_ERROR")
        self.assertEqual(len(self.transport.calls), 1)

    def test_cancel_during_request_is_aborted(self):
        self.setup([])
        def cancelled(deadline, event):
            event.set()
            return dict(errcode=0, status="SUCCESS", robot_name="灵跃", **ECHOED)
        self.transport.script = [cancelled]
        self.error("ABORTED")
        self.assertEqual(len(self.transport.calls), 1)

    def test_http_api_and_json_errors_match_poll_stage(self):
        bad = [
            (Response(302, DEVICE_CODE.encode()), "HTTP_ERROR"),
            (Response(500, DEVICE_CODE.encode()), "HTTP_ERROR"),
            (Response(200, b"not json " + DEVICE_CODE.encode()), "PROTOCOL_ERROR"),
            (Response(200, b"[]"), "PROTOCOL_ERROR"),
            (Response(200, b'{"errcode":NaN}'), "PROTOCOL_ERROR"),
            (dict(errcode=False, errmsg=SECRET), "PROTOCOL_ERROR"),
            (dict(errcode="0"), "PROTOCOL_ERROR"),
            (dict(errcode=None), "PROTOCOL_ERROR"),
            ({}, "PROTOCOL_ERROR"),
            (dict(errcode=123, errmsg=SECRET), "API_ERROR"),
        ]
        for value, code in bad:
            with self.subTest(code=code, value_type=type(value).__name__):
                self.setup([value])
                error = self.error(code)
                self.assertEqual(len(self.transport.calls), 1)
                if code == "API_ERROR":
                    self.assertEqual(error.server_code, 123)
                if code == "HTTP_ERROR":
                    self.assertEqual(error.http_status, value.status)


class ExampleTests(unittest.TestCase):
    def test_no_arguments_is_help_without_network(self):
        import example
        with patch("example.register_app") as register, contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(example.main([]), 0)
            register.assert_not_called()
        self.assertIn("--mock", output.getvalue())
        self.assertIn("--run", output.getvalue())
        self.assertIn("--robot-name", output.getvalue())
        self.assertIn("--welcome-message", output.getvalue())

    def test_mock_and_live_example_do_not_print_credentials(self):
        import example
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(example.main(["--mock"]), 0)
        self.assertIn("注册完成", output.getvalue())
        with patch("example.fetch_robot_name") as fetch, \
                patch("example.register_app",
                      return_value=Credentials("private-id", SECRET, "STREAM", DEVICE_CODE)) as register:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(example.main(["--run"]), 0)
        register.assert_called_once()
        fetch.assert_not_called()  # --run never sends the extra poll on its own
        self.assertIn("欢迎语", output.getvalue())
        self.assertNotIn(SECRET, output.getvalue())
        self.assertNotIn(DEVICE_CODE, output.getvalue())
        self.assertNotIn("private-id", output.getvalue())

    def test_mock_scope_link_is_labelled_and_preserves_source_without_credentials(self):
        import example
        for argv, expected_query in [(["--mock"], "clientId=offline-client"),
                                     (["--mock", "--source", " 来源 & #?= "],
                                      "clientId=offline-client&source=+%E6%9D%A5%E6%BA%90+%26+%23%3F%3D+")]:
            with self.subTest(argv=argv):
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(example.main(argv), 0)
                text = output.getvalue()
                self.assertIn("权限补充引导链接（模拟生成，未打开、未授权；仅企业内部应用）", text)
                self.assertIn("https://open-dev.dingtalk.com/page/scope?" + expected_query, text)
                self.assertNotIn("client_secret", text)
                self.assertNotIn("device_code", text)
                for private in (SECRET, "offline-secret", "offline-device"):
                    self.assertNotIn(private, text)

    def test_run_scope_hint_does_not_build_or_open_link(self):
        import example
        credentials = Credentials("private-id", SECRET, "STREAM", DEVICE_CODE)
        with patch("example.build_scope_grant_link") as build, \
                patch("example.register_app", return_value=credentials), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(example.main(["--run", "--source", "live-source"]), 0)
        build.assert_not_called()
        text = output.getvalue()
        self.assertIn("如需补充权限", text)
        self.assertIn("未生成、未打开链接，也未授权", text)
        self.assertNotIn("https://open-dev.dingtalk.com/page/scope", text)
        self.assertNotIn("private-id", text)
        self.assertNotIn(SECRET, text)
        self.assertNotIn(DEVICE_CODE, text)

    def test_mock_robot_name_printed_and_labelled_without_credentials(self):
        import example
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(example.main(["--mock", "--robot-name", "  灵跃  "]), 0)
        text = output.getvalue()
        self.assertIn("机器人名称：灵跃（模拟数据）", text)
        self.assertIn("注册完成", text)
        self.assertIn("状态：SUCCESS", text)
        for private in (SECRET, "offline-secret", "offline-device", "settings", "defaultRobotName"):
            self.assertNotIn(private, text)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(example.main(["--mock"]), 0)
        self.assertIn("机器人名称：MOCK 机器人（模拟数据）", output.getvalue())

    def test_run_robot_name_printed_only_when_server_returns_it(self):
        import example
        for robot_name, expected in [("灵跃", "机器人名称：灵跃。"), (None, "服务端未返回机器人名称")]:
            with self.subTest(robot_name=robot_name):
                credentials = Credentials("private-id", SECRET, "STREAM", DEVICE_CODE, robot_name=robot_name)
                with patch("example.fetch_robot_name") as fetch, \
                        patch("example.register_app", return_value=credentials) as register:
                    with contextlib.redirect_stdout(io.StringIO()) as output:
                        self.assertEqual(example.main(["--run", "--robot-name", "灵跃"]), 0)
                register.assert_called_once()
                fetch.assert_not_called()
                self.assertEqual(register.call_args.kwargs["robot_name"], "灵跃")
                self.assertIsNone(register.call_args.kwargs["welcome_message"])
                self.assertIn(expected, output.getvalue())
                self.assertNotIn("模拟", output.getvalue())
                self.assertNotIn(SECRET, output.getvalue())
                self.assertNotIn(DEVICE_CODE, output.getvalue())
                self.assertNotIn("private-id", output.getvalue())
        with patch("example.register_app",
                   return_value=Credentials("private-id", SECRET, "STREAM", DEVICE_CODE)) as register:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(example.main(["--run"]), 0)
        self.assertIsNone(register.call_args.kwargs["robot_name"])

    def test_cli_rejects_invalid_robot_name_before_any_request(self):
        import example
        for name in ["😀" * 33, "a" * 65]:
            with self.subTest(name=name[:12]):
                with patch.object(example._MockTransport, "post") as post, \
                        contextlib.redirect_stdout(io.StringIO()) as output, \
                        contextlib.redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(example.main(["--mock", "--robot-name", name]), 1)
                post.assert_not_called()
                self.assertIn("INVALID_OPTIONS at validate", errors.getvalue())
                self.assertNotIn("注册完成", output.getvalue())

    def test_mock_welcome_message_and_renamed_robot_without_credentials(self):
        import example
        with patch("example.fetch_robot_name", wraps=example.fetch_robot_name) as fetch, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(example.main(["--mock", "--robot-name", "灵跃", "--welcome-message", " 你好 "]), 0)
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args, ("offline-device",))  # the device code from the result
        text = output.getvalue()
        self.assertIn("机器人名称：灵跃（模拟数据）", text)
        self.assertIn("自定义欢迎语：你好（模拟数据，未发送）", text)
        self.assertIn("再次 poll 查询当前名称：当前机器人名称：灵跃（已改名）（模拟数据，非服务端返回）", text)
        self.assertIn("状态：SUCCESS", text)
        for private in (SECRET, "offline-secret", "offline-device", "offline-agent",
                        "offline-robot", "offline-unified", "settings", "defaultRobotName"):
            self.assertNotIn(private, text)

    def test_mock_blank_welcome_message_prints_nothing_about_it(self):
        import example
        with patch("example.fetch_robot_name", wraps=example.fetch_robot_name) as fetch, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(example.main(["--mock", "--welcome-message", "   "]), 0)
        self.assertEqual(fetch.call_args.args, ("offline-device",))
        self.assertIn("机器人名称：MOCK 机器人（已改名）（模拟数据，非服务端返回）", output.getvalue())
        self.assertNotIn("自定义欢迎语", output.getvalue())

    def test_run_welcome_message_notice_without_extra_request(self):
        import example
        credentials = Credentials("private-id", SECRET, "STREAM", DEVICE_CODE)
        with patch("example.fetch_robot_name") as fetch, \
                patch("example.register_app", return_value=credentials) as register:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(example.main(["--run", "--welcome-message", " 你好 "]), 0)
        register.assert_called_once()
        self.assertEqual(register.call_args.kwargs["welcome_message"], " 你好 ")
        fetch.assert_not_called()
        text = output.getvalue()
        self.assertIn("已提供自定义欢迎语", text)
        self.assertIn("发给创建人", text)  # told when the greeting is sent
        self.assertIn("自定义欢迎语：你好", text)  # echoed stripped, without a mock label
        self.assertNotIn("模拟", text)
        self.assertNotIn("再次 poll", text)
        self.assertNotIn(SECRET, text)
        self.assertNotIn(DEVICE_CODE, text)

    def test_cli_rejects_invalid_welcome_message_before_any_request(self):
        import example
        for text in ["a" * 500, "😀" * 500]:
            with self.subTest(length=len(text)):
                with patch.object(example._MockTransport, "post") as post, \
                        contextlib.redirect_stdout(io.StringIO()) as output, \
                        contextlib.redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(example.main(["--mock", "--welcome-message", text]), 1)
                post.assert_not_called()
                self.assertIn("INVALID_OPTIONS at validate", errors.getvalue())
                self.assertNotIn("注册完成", output.getvalue())


if __name__ == "__main__":
    unittest.main()
