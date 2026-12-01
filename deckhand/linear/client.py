from __future__ import annotations

import http.client
import io
import json
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from deckhand import __version__
from deckhand.linear.meter import LIMITED, Headers, Meter, name_of, wait_words
from deckhand.step import Refusal

HOST = "api.linear.app"
URL = f"https://{HOST}/graphql"
TIMEOUT_SECONDS = 30
CONFLICT_PREFIX = "conflict on insert of"
DUPLICATE_URL = "duplicate url"
USER_AGENT = f"deckhand/{__version__}"

Transport = Callable[[urllib.request.Request], bytes]


class LinearError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class DuplicateId(LinearError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message)
        self.entity = message.removeprefix(CONFLICT_PREFIX).strip()


class DuplicateUrl(LinearError):
    pass


class Unauthorized(Refusal):
    pass


class Reply(bytes):
    headers: Headers = {}


def _reply(body: bytes, headers: Headers) -> Reply:
    reply = Reply(body)
    reply.headers = headers
    return reply


DROPPED = (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError, ssl.SSLEOFError)


def _connect() -> http.client.HTTPSConnection:
    proxy = urllib.request.getproxies().get("https")
    if not proxy or urllib.request.proxy_bypass(HOST):
        return http.client.HTTPSConnection(HOST, timeout=TIMEOUT_SECONDS)
    address = urllib.parse.urlsplit(proxy if "://" in proxy else f"http://{proxy}")
    connection = http.client.HTTPSConnection(address.hostname, address.port, timeout=TIMEOUT_SECONDS)
    connection.set_tunnel(HOST)
    return connection


class KeepAliveTransport:
    def __init__(
        self,
        connect: Callable[[], http.client.HTTPSConnection] = _connect,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._connect = connect
        self._clock = clock
        self._down_at = 0.0
        self._connection: http.client.HTTPSConnection | None = None
        self._down: OSError | http.client.HTTPException | None = None
        self._lock = threading.Lock()

    def reset(self) -> None:
        with self._lock:
            if self._connection is not None:
                self._connection.close()
            self._connection = None
            self._down = None

    # The linker and the worker share this transport across threads, so a revive never closes the connection.
    def revive(self, older_than: float = 0.0) -> None:
        with self._lock:
            if self._clock() - self._down_at >= older_than:
                self._down = None

    def __call__(self, request: urllib.request.Request) -> bytes:
        with self._lock:
            if self._down is not None:
                raise self._down
            try:
                return self._send(request)
            except urllib.error.HTTPError:
                raise
            except (OSError, http.client.HTTPException) as error:
                self._down = error
                self._down_at = self._clock()
                raise

    def _send(self, request: urllib.request.Request) -> bytes:
        reused = self._connection is not None
        try:
            return self._exchange(request)
        except DROPPED:
            if not reused:
                raise
            return self._exchange(request)

    def _exchange(self, request: urllib.request.Request) -> bytes:
        if self._connection is None:
            self._connection = self._connect()
        try:
            self._connection.request(
                request.get_method(), request.selector, body=request.data, headers=dict(request.header_items())
            )
            response = self._connection.getresponse()
            body = response.read()
        except BaseException:
            self._connection.close()
            self._connection = None
            raise
        if not 200 <= response.status < 300:
            raise urllib.error.HTTPError(
                request.full_url, response.status, response.reason, response.headers, io.BytesIO(body)
            )
        return _reply(body, response.headers)


default_transport = KeepAliveTransport()


def _error_from(errors: list) -> LinearError:
    first = errors[0] if errors and isinstance(errors[0], dict) else {}
    extensions = first.get("extensions")
    code = extensions.get("code") if isinstance(extensions, dict) else None
    code = code if isinstance(code, str) else "graphql"
    message = first.get("message")
    message = message if isinstance(message, str) else "request failed"
    if code == "INPUT_ERROR" and message.startswith(CONFLICT_PREFIX):
        return DuplicateId(code, message)
    if code == "INPUT_ERROR" and DUPLICATE_URL in message.lower():
        return DuplicateUrl(code, message)
    return LinearError(code, message)


def _parse(raw: bytes) -> dict:
    try:
        body = json.loads(raw)
    except ValueError:
        raise LinearError("bad_response", "the response was not JSON") from None
    if not isinstance(body, dict):
        raise LinearError("bad_response", "the response was not an object")
    return body


class LinearClient:
    def __init__(
        self,
        token: Callable[[], str],
        on_unauthorized: Callable[[], None],
        transport: Transport = default_transport,
        source: str = "the Linear credentials",
        meter: Meter | None = None,
    ) -> None:
        self._token = token
        self._on_unauthorized = on_unauthorized
        self._transport = transport
        self._source = source
        self._meter = meter if meter is not None else Meter()

    def query(self, document: str, variables: dict) -> dict:
        payload = json.dumps({"query": document, "variables": variables}).encode()
        try:
            raw, headers = self._send(payload)
        except Unauthorized:
            self._on_unauthorized()
            try:
                raw, headers = self._send(payload)
            except Unauthorized:
                raise Unauthorized(f"unauthorized: check {self._source}") from None
        body = _parse(raw)
        errors = body.get("errors")
        error = _error_from(errors if isinstance(errors, list) else []) if errors else None
        limited = error is not None and error.code == LIMITED
        until = self._meter.heard(name_of(document), headers, limited)
        if limited and until is not None:
            words = wait_words(until, self._meter.now())
            raise LinearError(LIMITED, f"Linear's rate limit is spent until {words}; run the same call again then")
        if error is not None:
            raise error
        data = body.get("data")
        if not isinstance(data, dict):
            raise LinearError("bad_response", "the response held no data")
        return data

    def _send(self, payload: bytes) -> tuple[bytes, Headers]:
        request = urllib.request.Request(
            URL,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT, "Authorization": self._token()},
        )
        try:
            raw = self._transport(request)
            return raw, raw.headers if isinstance(raw, Reply) else {}
        except urllib.error.HTTPError as error:
            if error.code == 401:
                raise Unauthorized("unauthorized") from None
            try:
                body = error.read()
            except (OSError, http.client.HTTPException):
                body = b""
            try:
                parsed = json.loads(body)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and parsed.get("errors"):
                return body, error.headers or {}
            raise LinearError("http", f"Linear answered HTTP {error.code}") from None
        except (urllib.error.URLError, OSError, http.client.HTTPException):
            raise LinearError("network", "could not reach Linear") from None
        except ValueError:
            raise LinearError("credentials", "the credential cannot be sent as a header") from None
