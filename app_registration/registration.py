"""Synchronous, standard-library-only DingTalk registration (Python >= 3.10).

No request is retried. See README.md for cancellation and dependency contracts.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import http.client
import inspect
import json
import math
import socket
import ssl
import threading
import time
from typing import Callable, Protocol
from urllib.parse import urlencode, urlsplit

BASE_URL = "https://oapi.dingtalk.com"
MAX_RESPONSE_BYTES = 1024 * 1024
_PATHS = {f"/app/registration/{stage}" for stage in ("init", "begin", "poll")}
_INTERMEDIATE = {"WAITING", "SCANNED", "CREATING", "SELECTING", "PUBLISHING", "APPROVING"}
_TERMINAL = {"SUCCESS", "FAIL", "EXPIRED"}


class RegistrationError(Exception):
    """Only safe structured metadata; never retains a body or original exception."""

    def __init__(self, code: str, stage: str, *, http_status: int | None = None,
                 server_code: int | float | None = None):
        self.code = code
        self.stage = stage
        self.http_status = http_status
        self.server_code = server_code
        message = f"{code} at {stage}"
        if code in {"INIT_OUTCOME_UNKNOWN", "BEGIN_OUTCOME_UNKNOWN"}:
            message += "; outcome unknown, do not blindly retry"
        super().__init__(message)


@dataclass(frozen=True, repr=False)
class Credentials:
    client_id: str
    client_secret: str
    mode: str
    device_code: str  # session secret: re-polling with it returns the credentials; never log
    agent_id: str | None = None
    robot_code: str | None = None
    unified_app_id: str | None = None
    robot_name: str | None = None  # effective published name returned by poll; not a secret
    user_id: str | None = None  # staffId of the user who completed authorization
    corp_id: str | None = None  # corpId of the organization that owns the app

    def __repr__(self) -> str:
        return "Credentials(<redacted>)"

    __str__ = __repr__


@dataclass(frozen=True)
class QRCode:
    url: str = field(repr=False)
    verification_uri: str = field(repr=False)
    user_code: str = field(repr=False)
    expires_in: int
    expires_at: int  # Unix milliseconds, for display only


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes = field(repr=False)


class Transport(Protocol):
    def post(self, path: str, payload: dict, *, deadline: float,
             cancel_event: threading.Event) -> Response:
        """One request, no retries; honor monotonic deadline and cancellation."""
        ...


class TransportCancelled(Exception):
    pass


class TransportTimeout(Exception):
    pass


class TransportFailure(Exception):
    pass


class ResponseTooLarge(Exception):
    pass


class _ConnectionControl:
    def __init__(self):
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.socket: socket.socket | None = None

    def stop(self):
        self.stopped.set()
        with self.lock:
            sock = self.socket
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass


class HTTPSJSONTransport:
    """Verified TLS, fixed host, JSON POST, no redirects/proxies/retries.

    The supervisor returns on cancellation/deadline even if DNS cannot be
    interrupted. A daemon worker checks stop before sending and between reads.
    Socket shutdown is best effort; a sent request cannot be rolled back.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic):
        self.clock = clock

    def post(self, path: str, payload: dict, *, deadline: float,
             cancel_event: threading.Event) -> Response:
        if cancel_event.is_set():
            raise TransportCancelled()
        if self.clock() >= deadline:
            raise TransportTimeout()
        if path not in _PATHS:
            raise TransportFailure()
        encoded = None
        try:
            encoded = json.dumps(payload, ensure_ascii=True, allow_nan=False).encode("utf-8")
        except Exception:
            pass
        if encoded is None:
            raise TransportFailure()

        control = _ConnectionControl()
        done = threading.Event()
        outcome: dict = {}

        def remaining_timeout() -> float:
            remaining = deadline - self.clock()
            if control.stopped.is_set() or cancel_event.is_set():
                raise TransportCancelled()
            if remaining <= 0:
                raise TransportTimeout()
            # Honor the actual remaining request budget. The supervisor handles
            # prompt cancellation separately; a short polling socket timeout
            # would incorrectly fail healthy requests before their 15s budget.
            return remaining

        def worker():
            connection = None
            response = None
            try:
                connection = http.client.HTTPSConnection(
                    "oapi.dingtalk.com", timeout=remaining_timeout(),
                    context=ssl.create_default_context(),
                )
                connection.connect()
                network_socket = connection.sock
                with control.lock:
                    control.socket = network_socket
                network_socket.settimeout(remaining_timeout())
                connection.request("POST", path, body=encoded, headers={
                    "Content-Type": "application/json", "Accept": "application/json",
                    "Connection": "close",
                })
                network_socket.settimeout(remaining_timeout())
                response = connection.getresponse()
                # Do not read an error/redirect body, and never follow Location.
                if not 200 <= response.status < 300:
                    outcome["response"] = Response(response.status, b"")
                else:
                    chunks = []
                    size = 0
                    while True:
                        network_socket.settimeout(remaining_timeout())
                        chunk = response.read(min(65536, MAX_RESPONSE_BYTES + 1 - size))
                        size += len(chunk)
                        if size > MAX_RESPONSE_BYTES:
                            raise ResponseTooLarge()
                        if not chunk:
                            break
                        chunks.append(chunk)
                        if response.isclosed():
                            break
                    if response.length is not None and response.length > 0:
                        raise TransportFailure()
                    outcome["response"] = Response(response.status, b"".join(chunks))
            except (TimeoutError, TransportTimeout):
                outcome["failure"] = "timeout"
            except TransportCancelled:
                outcome["failure"] = "cancelled"
            except ResponseTooLarge:
                outcome["failure"] = "large"
            except Exception:
                outcome["failure"] = "transport"
            finally:
                if response is not None:
                    try:
                        response.close()
                    except Exception:
                        pass
                if connection is not None:
                    try:
                        connection.close()
                    except Exception:
                        pass
                done.set()

        thread = threading.Thread(target=worker, name="registration-https", daemon=True)
        thread.start()
        try:
            while True:
                if cancel_event.is_set():
                    raise TransportCancelled()
                remaining = deadline - self.clock()
                if remaining <= 0:
                    raise TransportTimeout()
                if done.wait(min(0.05, remaining)):
                    break
        finally:
            # Also stop the worker if the caller interrupts with KeyboardInterrupt.
            if not done.is_set():
                control.stop()
        if cancel_event.is_set():
            control.stop()
            raise TransportCancelled()
        if self.clock() >= deadline:
            control.stop()
            raise TransportTimeout()
        failure = outcome.get("failure")
        if failure == "timeout":
            raise TransportTimeout()
        if failure == "cancelled":
            raise TransportCancelled()
        if failure == "large":
            raise ResponseTooLarge()
        if failure or "response" not in outcome:
            raise TransportFailure()
        return outcome["response"]


def build_scope_grant_link(client_id: str, source: str | None = None) -> str:
    """Build a guidance link only; never opens it or changes application scopes."""
    if not _nonempty(client_id) or (source is not None and not isinstance(source, str)):
        raise RegistrationError("INVALID_OPTIONS", "validate")
    parameters = [("clientId", client_id.strip())]
    if source is not None:
        parameters.append(("source", source))
    return "https://open-dev.dingtalk.com/page/scope?" + urlencode(parameters)


def _sync_callable(value) -> bool:
    return (callable(value)
            and not inspect.iscoroutinefunction(value)
            and not inspect.isasyncgenfunction(value)
            and not inspect.iscoroutinefunction(getattr(value, "__call__", None))
            and not inspect.isasyncgenfunction(getattr(value, "__call__", None)))


def _https_url(value) -> bool:
    if not isinstance(value, str) or not value or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
        return False
    valid = False
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
        valid = (parsed.scheme.lower() == "https" and bool(host)
                 and parsed.username is None and parsed.password is None
                 and not any(c in parsed.netloc for c in "\\%")
                 and (port is None or 1 <= port <= 65535))
    except Exception:
        pass
    return valid


def _positive_seconds(value) -> bool:
    valid = False
    try:
        valid = type(value) in (int, float) and value > 0 and math.isfinite(value)
    except (OverflowError, ValueError):
        pass
    return valid


def _positive_int(value) -> bool:
    return type(value) is int and value > 0


def _nonempty(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid_robot_name(value) -> bool:
    """None or blank means "not provided"; otherwise a str of at most 64 UTF-16 units."""
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    try:
        # Same count as Java String.length(): supplementary characters count as 2.
        return len(value.strip().encode("utf-16-le")) // 2 <= 64
    except UnicodeEncodeError:
        return False  # lone surrogates are not a name that can be sent


def _valid_welcome_message(value) -> bool:
    """None or blank means "not provided"; otherwise a str of fewer than 500 code points."""
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    # Counted in Unicode code points (len), not UTF-16 units: one emoji is one.
    return len(value.strip()) < 500


def _nonblank(value):
    """None and whitespace-only strings mean "no name"; any other str is returned as-is."""
    return value if isinstance(value, str) and value.strip() else None


def _check(cancel_event, deadline, clock, stage):
    if cancel_event.is_set():
        raise RegistrationError("ABORTED", stage)
    if clock() >= deadline:
        raise RegistrationError("TIMEOUT", stage)


def _capped_deadline(start, seconds, limit):
    # Compare before adding: valid JSON integers can exceed float's range.
    return limit if seconds >= limit - start else start + seconds


def _reject_constant(_value):
    raise ValueError()


def _json_object(body):
    result = None
    try:
        result = json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
    except Exception:
        pass
    return result if isinstance(result, dict) else None


def _exchange(transport, clock, cancel_event, stage, payload, *, deadline, request_timeout,
              start_before=None):
    """One POST plus HTTP/JSON/errcode validation; returns (object, started).

    deadline bounds the whole operation in the clock domain; pass math.inf when
    only request_timeout applies. Nothing is retried.
    """
    start_limit = deadline if start_before is None else min(deadline, start_before)
    _check(cancel_event, start_limit, clock, stage)
    started = clock()
    if started >= start_limit:
        raise RegistrationError("TIMEOUT", stage)
    request_deadline = _capped_deadline(started, request_timeout, deadline)
    failure = None
    response = None
    try:
        response = transport.post(f"/app/registration/{stage}", payload,
                                  deadline=request_deadline, cancel_event=cancel_event)
    except (TransportTimeout, TimeoutError):
        failure = "timeout"
    except TransportCancelled:
        failure = "cancelled"
    except ResponseTooLarge:
        failure = "large"
    except Exception:
        failure = "transport"
    # Raise outside except: even __context__ must not retain sensitive data.
    _check(cancel_event, deadline, clock, stage)
    if failure == "cancelled":
        raise RegistrationError("ABORTED", stage)
    if failure == "timeout" or clock() >= request_deadline:
        code = {"init": "INIT_OUTCOME_UNKNOWN", "begin": "BEGIN_OUTCOME_UNKNOWN"}.get(stage, "REQUEST_TIMEOUT")
        raise RegistrationError(code, stage)
    if failure == "large":
        raise RegistrationError("PROTOCOL_ERROR", stage)
    if failure:
        code = {"init": "INIT_OUTCOME_UNKNOWN", "begin": "BEGIN_OUTCOME_UNKNOWN"}.get(stage, "TRANSPORT_ERROR")
        raise RegistrationError(code, stage)
    if not isinstance(response, Response) or type(response.status) is not int:
        raise RegistrationError("PROTOCOL_ERROR", stage)
    if not 200 <= response.status < 300:
        raise RegistrationError("HTTP_ERROR", stage, http_status=response.status)
    if not isinstance(response.body, bytes) or len(response.body) > MAX_RESPONSE_BYTES:
        raise RegistrationError("PROTOCOL_ERROR", stage)
    data = _json_object(response.body)
    if data is None:
        raise RegistrationError("PROTOCOL_ERROR", stage)
    code = data.get("errcode")
    if type(code) not in (int, float) or (type(code) is float and not math.isfinite(code)):
        raise RegistrationError("PROTOCOL_ERROR", stage)
    if code != 0:
        raise RegistrationError("API_ERROR", stage, server_code=code)
    _check(cancel_event, deadline, clock, stage)
    return data, started


def _notify(callback, value, cancel_event, deadline, clock):
    _check(cancel_event, deadline, clock, "callback")
    failed = False
    result = None
    try:
        result = callback(value)
    except Exception:
        failed = True
    if inspect.isawaitable(result) or inspect.isasyncgen(result):
        failed = True
        # Close native coroutine objects to avoid an unawaited-coroutine warning.
        if inspect.iscoroutine(result):
            try:
                result.close()
            except Exception:
                pass
    if failed:
        raise RegistrationError("CALLBACK_ERROR", "callback")
    _check(cancel_event, deadline, clock, "callback")


def _default_sleep(seconds, *, deadline, cancel_event):
    cancel_event.wait(seconds)


def register_app(
    on_qr_code: Callable[[QRCode], None] | None = None, *,
    mode: str = "STREAM",
    outgoing_url: str | None = None,
    source: str | None = None,
    robot_name: str | None = None,
    welcome_message: str | None = None,
    on_status: Callable[[str], None] | None = None,
    on_scope_grant_ready: Callable[[dict], None] | None = None,
    cancel_event: threading.Event | None = None,
    timeout: float = 2 * 60 * 60,
    request_timeout: float = 15.0,
    transport: Transport | None = None,
    clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
    sleep: Callable = _default_sleep,
) -> Credentials:
    """Register once; callbacks are synchronous; credentials are never logged.

    Injected clock/transport/sleep must use the same monotonic time domain.
    sleep(seconds, *, deadline, cancel_event) and transport.post must cooperate
    with cancellation/deadlines. Arbitrary user code cannot be forcibly stopped.

    robot_name, when given, only pre-fills the robot name on the authorization
    page; it is sent as the JSON string settings={"defaultRobotName": ...}.
    The effective, published name is what the server returns as
    Credentials.robot_name, which may be absent.

    welcome_message, when given, is the top-level begin field of the same name:
    a custom greeting the new robot sends to the creator once the app is
    published or approved. It is independent of robot_name and never goes into
    settings. Credentials.device_code is the session secret; while it is valid,
    fetch_robot_name can re-poll the finished session with it.

    on_scope_grant_ready receives only a scope-page URL, the successful client_id
    and a non-blank registration source (when provided). It grants no permissions.
    """
    if (not _sync_callable(on_qr_code)
            or (on_status is not None and not _sync_callable(on_status))
            or (on_scope_grant_ready is not None and not _sync_callable(on_scope_grant_ready))
            or not isinstance(mode, str) or mode not in ("STREAM", "HTTPS")
            or (mode == "STREAM" and outgoing_url is not None)
            or (mode == "HTTPS" and not _https_url(outgoing_url))
            or (source is not None and not isinstance(source, str))
            or not _valid_robot_name(robot_name)
            or not _valid_welcome_message(welcome_message)
            or not _positive_seconds(timeout) or not _positive_seconds(request_timeout)
            or (cancel_event is not None and not isinstance(cancel_event, threading.Event))
            or not all(_sync_callable(f) for f in (clock, wall_clock, sleep))
            or (transport is not None and not _sync_callable(getattr(transport, "post", None)))):
        raise RegistrationError("INVALID_OPTIONS", "validate")

    cancel_event = cancel_event if cancel_event is not None else threading.Event()
    deadline = clock() + timeout
    _check(cancel_event, deadline, clock, "validate")
    transport = transport if transport is not None else HTTPSJSONTransport(clock=clock)

    def request(stage, payload, *, start_before=None):
        # `deadline` is read at call time: it is narrowed by the device TTL after begin.
        return _exchange(transport, clock, cancel_event, stage, payload, deadline=deadline,
                         request_timeout=request_timeout, start_before=start_before)

    init, init_started = request("init", {} if source is None else {"source": source})
    if not _nonempty(init.get("nonce")) or not _positive_int(init.get("expires_in")):
        raise RegistrationError("PROTOCOL_ERROR", "init")
    nonce_deadline = _capped_deadline(init_started, init["expires_in"], deadline)
    _check(cancel_event, nonce_deadline, clock, "begin")
    begin_body = {"nonce": init["nonce"], "mode": mode}
    if mode == "HTTPS":
        begin_body["outgoing_url"] = outgoing_url
    if robot_name is not None:
        robot_name = robot_name.strip()
        if robot_name:
            # settings is a JSON *string* holding exactly one key.
            begin_body["settings"] = json.dumps({"defaultRobotName": robot_name}, separators=(",", ":"))
    if welcome_message is not None:
        welcome_message = welcome_message.strip()
        if welcome_message:
            # A top-level string, never inside settings; independent of robot_name.
            begin_body["welcome_message"] = welcome_message
    begin, begin_started = request("begin", begin_body, start_before=nonce_deadline)
    if (not all(_nonempty(begin.get(k)) for k in ("device_code", "user_code"))
            or not all(_https_url(begin.get(k)) for k in ("verification_uri", "verification_uri_complete"))
            or not all(_positive_int(begin.get(k)) for k in ("expires_in", "interval"))):
        raise RegistrationError("PROTOCOL_ERROR", "begin")
    deadline = _capped_deadline(begin_started, begin["expires_in"], deadline)
    _check(cancel_event, deadline, clock, "begin")
    remaining = deadline - clock()
    qr = QRCode(url=begin["verification_uri_complete"],
                verification_uri=begin["verification_uri"], user_code=begin["user_code"],
                expires_in=math.floor(remaining), expires_at=int((wall_clock() + remaining) * 1000))
    _notify(on_qr_code, qr, cancel_event, deadline, clock)

    previous = None
    while True:
        wake_at = _capped_deadline(clock(), begin["interval"], deadline)
        while clock() < wake_at:
            _check(cancel_event, deadline, clock, "poll")
            failed = False
            try:
                sleep(max(0, wake_at - clock()), deadline=deadline, cancel_event=cancel_event)
            except Exception:
                failed = True
            _check(cancel_event, deadline, clock, "poll")
            if failed:
                raise RegistrationError("TRANSPORT_ERROR", "poll")
        _check(cancel_event, deadline, clock, "poll")
        poll, _ = request("poll", {"device_code": begin["device_code"]})
        status = poll.get("status")
        if not isinstance(status, str) or status not in _INTERMEDIATE | _TERMINAL:
            raise RegistrationError("PROTOCOL_ERROR", "poll")
        credentials = None
        if status == "SUCCESS":
            if not all(_nonempty(poll.get(k)) for k in ("client_id", "client_secret")):
                raise RegistrationError("PROTOCOL_ERROR", "poll")
            if (any(k in poll and not isinstance(poll[k], str) for k in ("agent_id", "robot_code", "unified_app_id"))
                    or any(k in poll and poll[k] is not None and not isinstance(poll[k], str)
                           for k in ("robot_name", "user_id", "corp_id"))):
                raise RegistrationError("PROTOCOL_ERROR", "poll")
            returned_mode = poll.get("mode", "STREAM" if mode == "STREAM" else None)
            if returned_mode != mode:
                raise RegistrationError("PROTOCOL_ERROR", "poll")
            # Only SUCCESS may expose these optional fields; never derive them
            # from the requested defaultRobotName or any other response field.
            credentials = Credentials(poll["client_id"], poll["client_secret"], returned_mode,
                                      begin["device_code"], poll.get("agent_id"), poll.get("robot_code"),
                                      poll.get("unified_app_id"), _nonblank(poll.get("robot_name")),
                                      poll.get("user_id"), poll.get("corp_id"))
        if status != previous and on_status is not None:
            _notify(on_status, status, cancel_event, deadline, clock)
        previous = status
        _check(cancel_event, deadline, clock, "poll")
        if status == "SUCCESS":
            if on_scope_grant_ready is not None and _nonempty(source):
                scope_grant = {"client_id": credentials.client_id,
                               "url": build_scope_grant_link(credentials.client_id, source),
                               "source": source}
                _notify(on_scope_grant_ready, scope_grant, cancel_event, deadline, clock)
            return credentials
        if status in ("FAIL", "EXPIRED"):
            raise RegistrationError("REGISTRATION_FAILED" if status == "FAIL" else "SESSION_EXPIRED", "poll")


def fetch_robot_name(
    device_code: str, *,
    cancel_event: threading.Event | None = None,
    request_timeout: float = 15.0,
    transport: Transport | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> str | None:
    """Re-poll one finished session and return its *current* robot name.

    Read-only: exactly one POST /app/registration/poll with the device code; no
    init, no begin, no retry. SUCCESS yields the name as the server reports it
    now (None when absent or blank); FAIL/EXPIRED raise SESSION_EXPIRED. Any
    credentials echoed in the response are discarded. The device code is a
    session secret: never log it.
    """
    if (not _nonempty(device_code)
            or not _positive_seconds(request_timeout)
            or (cancel_event is not None and not isinstance(cancel_event, threading.Event))
            or not _sync_callable(clock)
            or (transport is not None and not _sync_callable(getattr(transport, "post", None)))):
        raise RegistrationError("INVALID_OPTIONS", "validate")
    cancel_event = cancel_event if cancel_event is not None else threading.Event()
    if cancel_event.is_set():
        raise RegistrationError("ABORTED", "validate")
    transport = transport if transport is not None else HTTPSJSONTransport(clock=clock)
    # No overall budget: only request_timeout applies, so a slow request is
    # REQUEST_TIMEOUT rather than TIMEOUT. Raises outside any except block.
    poll, _ = _exchange(transport, clock, cancel_event, "poll", {"device_code": device_code},
                        deadline=math.inf, request_timeout=request_timeout)
    status = poll.get("status")
    if status == "SUCCESS":
        name = poll.get("robot_name")
        if name is not None and not isinstance(name, str):
            raise RegistrationError("PROTOCOL_ERROR", "poll")
        return _nonblank(name)  # as reported, not stripped; everything else is dropped
    if status in ("FAIL", "EXPIRED"):
        raise RegistrationError("SESSION_EXPIRED", "poll")
    # WAITING and other states do not describe a finished session.
    raise RegistrationError("PROTOCOL_ERROR", "poll")
