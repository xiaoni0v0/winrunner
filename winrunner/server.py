"""WinRunner HTTP service and startup logic."""

import argparse
import hashlib
import hmac
import json
import logging
import math
import os
import re
import signal
import sys
import textwrap
import threading
import time
import traceback
from collections import OrderedDict
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from email.message import Message
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socket import SHUT_RDWR
from threading import BoundedSemaphore, Lock
from typing import Any, cast
from urllib.parse import parse_qsl, unquote, urlsplit

from . import __version__, config
from .runner import (
    ACTIVE_TASK_STATUSES,
    PROJECT_NAME,
    TERMINAL_TASK_STATUSES,
    APIError,
    Runner,
    ShutdownIncomplete,
    invalid,
    json_value,
    not_found,
)
from .winprocess import CpuSampler, health
from .winrunner_files import directory_listing, range_bounds


def health_snapshot(runner: Runner, sampler: CpuSampler) -> dict:
    return {
        **health(runner.base, time.monotonic() - runner.started_at, sampler),
        "run_id": runner.run_id,
        "version": __version__,
    }


DECIMAL = re.compile(r"[0-9]+\Z")
AUTH_BAN_SECONDS = 10
LOG = logging.getLogger("winrunner")
LOG_FILE = Path(__file__).resolve().with_name("winrunner.log")


class ServiceFormatter(logging.Formatter):
    def __init__(self, token: str):
        super().__init__()
        self.secrets = sorted(
            {token, json.dumps(token)[1:-1]} - {""}, key=len, reverse=True
        )

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        if record.exc_info is not None:
            kind, error, stack = record.exc_info
            if kind is not None:
                code = getattr(error, "winerror", None) or getattr(error, "errno", None)
                error_name = (
                    f"{kind.__name__}({code})"
                    if isinstance(code, int)
                    else kind.__name__
                )
                frames = " > ".join(
                    f"{Path(frame.filename).name}:{frame.lineno} {frame.name}"
                    for frame in traceback.extract_tb(stack)
                )
                message += f" | {error_name}: {frames}"
        for secret in self.secrets:
            message = message.replace(secret, "[redacted]")
        # Printable ASCII makes the bound independent of the console code page.
        message = "".join(c if c.isprintable() else ascii(c)[1:-1] for c in message)
        message = message.encode("ascii", "backslashreplace").decode("ascii")
        prefix = (
            f"{self.formatTime(record, '%Y-%m-%d %H:%M:%S')} {record.levelname:<7} "
        )
        return textwrap.fill(
            message,
            width=80,
            initial_indent=prefix,
            subsequent_indent=" " * len(prefix),
            break_on_hyphens=False,
        )


class ServiceFileHandler(logging.FileHandler):
    def __init__(self, path: Path, console: logging.Handler):
        super().__init__(path, mode="a", encoding="utf-8")
        self.console = console
        self.reported_error = False

    def handleError(self, record: logging.LogRecord) -> None:
        if not self.reported_error:
            self.reported_error = True
            warning = logging.LogRecord(
                record.name,
                logging.WARNING,
                __file__,
                0,
                "Cannot append to service log; console logging is still active",
                (),
                None,
            )
            self.console.handle(warning)


@contextmanager
def service_logging(path: Path, token: str):
    channels = (
        LOG,
        logging.getLogger("winrunner.runner"),
        logging.getLogger("winrunner.winprocess"),
    )
    previous = [(channel, channel.level, channel.propagate) for channel in channels]
    formatter = ServiceFormatter(token)
    console = logging.StreamHandler(sys.stdout)
    handlers: list[logging.Handler] = [console]
    console.setFormatter(formatter)
    try:
        disk = ServiceFileHandler(path, console)
    except OSError:
        disk = None
    if disk is not None:
        disk.setFormatter(formatter)
        handlers.append(disk)
    try:
        for channel in channels:
            channel.setLevel(logging.INFO)
            channel.propagate = False
            for handler in handlers:
                channel.addHandler(handler)
        if disk is None:
            LOG.warning("Cannot open service log %s; using stdout only", path)
        yield
    finally:
        for channel, level, propagate in previous:
            for handler in handlers:
                channel.removeHandler(handler)
            channel.setLevel(level)
            channel.propagate = propagate
        for handler in handlers:
            handler.close()


def uint(text, name):
    try:
        if DECIMAL.fullmatch(text):
            return int(text)
    except ValueError:
        pass
    raise invalid(f"{name} must be a non-negative integer")


def task_query(query):
    query = dict(query)
    include_input = query.pop("include_input", None)
    if include_input not in (None, "1"):
        raise invalid("include_input must be 1")
    offsets, tails = {}, {}
    for stream in ("stdout", "stderr"):
        offset_key, tail_key = stream + "_offset", stream + "_tail"
        offset = query.pop(offset_key, None)
        tail = query.pop(tail_key, None)
        if offset is not None and tail is not None:
            raise invalid(f"{offset_key} and {tail_key} cannot be combined")
        if offset is not None:
            offsets[stream] = uint(offset, offset_key)
        if tail is not None:
            size = uint(tail, tail_key)
            if not 1 <= size <= 1048576:
                raise invalid(f"{tail_key} must be between 1 and 1048576")
            tails[stream] = size
    limit = uint(query.pop("limit", "65536"), "limit")
    if not 1 <= limit <= 1048576:
        raise invalid("limit must be between 1 and 1048576")
    if query:
        raise invalid("Unexpected query parameter")
    options: dict[str, Any] = {"include_input": True} if include_input else {}
    if tails:
        options["tails"] = tails
    return (offsets, limit), options


@dataclass
class StartRecord:
    fingerprint: bytes
    response: tuple[int, dict] | None = None


class StartReplay:
    def __init__(self) -> None:
        self.lock = Lock()
        self.records: dict[tuple[str, str], StartRecord] = {}

    def submit(
        self,
        scope: str,
        key: str,
        raw: bytes,
        start: Callable[[], tuple[int, dict]],
        *,
        log_errors: bool,
        validate_new: Callable[[], None] | None = None,
    ) -> tuple[int, dict]:
        try:
            canonical = json.dumps(
                json_value(raw), sort_keys=True, separators=(",", ":")
            ).encode("ascii")
            fingerprint = hashlib.sha256(b"json\0" + canonical).digest()
        except (ValueError, RecursionError):
            fingerprint = hashlib.sha256(b"raw\0" + raw).digest()
        slot = (scope, key)
        with self.lock:
            record = self.records.get(slot)
            if record is not None:
                if record.fingerprint != fingerprint:
                    raise APIError(
                        409,
                        "idempotency_conflict",
                        "Key already used with different parameters",
                    )
                if record.response is None:
                    raise APIError(
                        409,
                        "idempotency_pending",
                        "Original submit is still processing; retry the same key",
                    )
                return record.response
            # Desktop preflight is local-only: do not use a replay slot for
            # form errors. Existing records always retain HTTP replay semantics.
            if validate_new is not None:
                validate_new()
            if len(self.records) >= 4096:
                raise APIError(
                    503,
                    "idempotency_capacity",
                    "Idempotency cache is full for this Runner run",
                )
            record = self.records[slot] = StartRecord(fingerprint)
        response = (
            500,
            {"error": {"code": "internal_error", "message": "Internal runner error"}},
        )
        stale_desktop_selection = False
        try:
            response = start()
        except APIError as exc:
            response = (exc.status, exc.response_payload())
            stale_desktop_selection = (
                validate_new is not None and exc.code == "project_changed"
            )
        except Exception:
            # The task may have started before this failure. Give the original
            # caller and replays the same generic 500, without starting again.
            if log_errors:
                LOG.exception("Start failed: %s", scope.split(":", 1)[0])
        finally:
            # Record the result before the caller attempts the HTTP write.
            with self.lock:
                if stale_desktop_selection:
                    # Stale desktop selections never reached a new project.
                    del self.records[slot]
                else:
                    record.response = response
        return response


class HTTPServer(ThreadingHTTPServer):
    token: bytes
    runner: Runner
    cpu_sampler: CpuSampler

    def __init__(self, *args, **kwargs):
        limit = getattr(config, "MAX_HTTP_CONNECTIONS", 64)
        if type(limit) is not int or limit < 1:
            raise ValueError("MAX_HTTP_CONNECTIONS must be a positive integer")
        self.connections = BoundedSemaphore(limit)
        self.start_replay = StartReplay()
        self._auth_lock = Lock()
        self._auth_deadlines: OrderedDict[str, float] = OrderedDict()
        super().__init__(*args, **kwargs)

    def authenticate(self, peer: str, headers: Message) -> int | None:
        """Return None for valid credentials, zero for failure, or a retry delay."""
        with self._auth_lock:
            now = time.monotonic()
            # Cooldowns never extend, so deadlines are in insertion order.
            while self._auth_deadlines:
                if next(iter(self._auth_deadlines.values())) > now:
                    break
                self._auth_deadlines.popitem(last=False)
            deadline = self._auth_deadlines.get(peer)
            if deadline is not None:
                return math.ceil(deadline - now)
            values = headers.get_all("Authorization", [])
            try:
                scheme, token = (
                    values[0].split(" ", 1) if len(values) == 1 else ("", "")
                )
                if scheme.lower() == "bearer" and hmac.compare_digest(
                    token.encode("ascii"), self.token
                ):
                    return None
            except ValueError:  # Includes UnicodeEncodeError.
                pass
            self._auth_deadlines[peer] = time.monotonic() + AUTH_BAN_SECONDS
            return 0

    def process_request(self, request, client_address):
        if not self.connections.acquire(blocking=False):
            body = b'{"error":{"code":"server_busy","message":"Too many HTTP connections"}}'
            try:
                # Discard one chunk without waiting for a complete request. If
                # the method is not known, don't risk sending a body to HEAD.
                request.settimeout(0.01)
                try:
                    prefix = request.recv(65536)
                except TimeoutError:
                    prefix = b""
                method, sep, _ = prefix.partition(b" ")
                known = bool(sep and re.fullmatch(rb"[A-Za-z]+", method))
                headers = (
                    b"Content-Type: application/json; charset=utf-8\r\n"
                    if known
                    else b""
                )
                response = (
                    b"HTTP/1.0 503 Service Unavailable\r\n"
                    b"Retry-After: 1\r\nCache-Control: no-store\r\nConnection: close\r\n"
                    + headers
                    + b"Content-Length: %d\r\n\r\n" % (len(body) if known else 0)
                )
                request.setblocking(False)
                request.sendall(
                    response + (body if known and method != b"HEAD" else b"")
                )
            except OSError:
                pass  # An overloaded connection must not stall the accept loop.
            finally:
                self.shutdown_request(request)
            if self.should_log_request(client_address):
                LOG.warning("HTTP connection limit reached peer=%s", client_address[0])
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()

    def handle_error(self, request, client_address):
        if self.should_log_request(client_address):
            LOG.exception("Unhandled HTTP handler error peer=%s", client_address[0])

    def should_log_request(self, client_address: tuple[str, int]) -> bool:
        return client_address[0] != "127.0.0.1"


class HTTPHandler(BaseHTTPRequestHandler):
    server: HTTPServer
    server_version = f"WinRunner/{__version__}"
    sys_version = ""

    def version_string(self) -> str:
        return self.server_version

    def setup(self):
        self.request.settimeout(30)
        super().setup()

    def log_request(self, code="-", size="-"):
        # BaseHTTPRequestHandler calls this when sending response headers.
        pass

    @staticmethod
    def route_key(parts: list[str]) -> tuple[str | None, ...]:
        key: tuple[str | None, ...] = (
            (parts[0], None, *parts[2:]) if len(parts) > 1 else tuple(parts)
        )
        if len(parts) >= 4 and parts[0] == "projects":
            key = (*key[:3], None, *key[4:])
        return key

    @staticmethod
    def route_name(key: tuple[str | None, ...]) -> str:
        return "/" + "/".join(part if part is not None else "{id}" for part in key)

    def log_incoming(self):
        if not self.server.should_log_request(self.client_address):
            return
        method = (
            self.command
            if self.command
            in {
                "GET",
                "POST",
                "DELETE",
                "HEAD",
                "PUT",
                "PATCH",
                "OPTIONS",
                "CONNECT",
                "TRACE",
            }
            else "other"
        )
        route_name = "unknown"
        details = []
        token = self.server.token.decode("ascii")

        def note(field, value):
            if value is not None:
                if token:
                    value = value.replace(token, "[redacted]")
                details.append(f"{field}={json.dumps(value, ensure_ascii=True)}")

        try:
            parts, raw_query = self.target()
        except APIError:
            pass
        else:
            key = self.route_key(parts)
            if key in self.routes:
                route_name = self.route_name(key)
                if len(parts) > 1 and parts[0] == "projects":
                    if PROJECT_NAME.fullmatch(parts[1]):
                        note("project", parts[1])
                    command_id = parts[3] if len(parts) > 3 else None
                else:
                    command_id = parts[1] if len(parts) > 1 else None
                if command_id and re.fullmatch(r"[0-9a-z]{1,32}", command_id):
                    note("id", command_id)
                try:
                    query = self.parse_query(raw_query)
                except APIError:
                    query = {}
                for field in (
                    "stdout_tail",
                    "stderr_tail",
                    "stdout_offset",
                    "stderr_offset",
                    "limit",
                    "entry_offset",
                    "entry_limit",
                    "include_input",
                ):
                    value = query.get(field, "")
                    if len(value) <= 20 and DECIMAL.fullmatch(value):
                        note(field, value)
                status = query.get("status")
                if status in ACTIVE_TASK_STATUSES | TERMINAL_TASK_STATUSES | {"active"}:
                    note("status", status)
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) == 1:
            length = lengths[0].strip()
            if len(length) <= 20 and DECIMAL.fullmatch(length):
                note("content_length", length)
        ranges = self.headers.get_all("Range", [])
        if len(ranges) == 1 and re.fullmatch(
            r"bytes=(?:[0-9]{1,20}-[0-9]{0,20}|-[0-9]{1,20})", ranges[0]
        ):
            note("range", ranges[0])
        LOG.info(
            "HTTP request %s %s peer=%s%s",
            method,
            route_name,
            self.client_address[0],
            " " + " ".join(details) if details else "",
        )

    def handle_one_request(self):
        # Keep the base request-line bounds, but route every method after auth.
        self.response_started = False
        self.file_response_aborted = False
        self.operation = "request"
        log_request = self.server.should_log_request(self.client_address)
        try:
            self.raw_requestline = self.rfile.readline(65537)
            if len(self.raw_requestline) > 65536:
                self.requestline = self.request_version = self.command = ""
                self.send_error(HTTPStatus.REQUEST_URI_TOO_LONG)
                return
            if not self.raw_requestline:
                self.close_connection = True
                return
            if self.parse_request():
                self.dispatch(self.command)
                self.wfile.flush()
        except TimeoutError:
            if log_request:
                LOG.warning("HTTP request timed out peer=%s", self.client_address[0])
            self.close_connection = True
        except ConnectionError:
            # A client may reset the connection during parsing or while we
            # send an error reply. There is no peer left to respond to.
            self.close_connection = True

    def parse_request(self):
        if not super().parse_request():
            return False
        self.log_incoming()
        retry = self.server.authenticate(self.client_address[0], self.headers)
        if retry is None:
            return True
        if retry == 0:
            self.reply(
                401,
                {
                    "error": {
                        "code": "unauthorized",
                        "message": "Valid Bearer token required",
                    }
                },
                {"WWW-Authenticate": "Bearer"},
            )
        else:
            self.reply(
                429,
                {
                    "error": {
                        "code": "auth_ip_banned",
                        "message": "IP temporarily blocked after failed authentication",
                    }
                },
                {"Retry-After": str(retry)},
            )
        return False

    def send_error(self, code, message=None, explain=None):
        reason = self.responses.get(code, ("HTTP error",))[0]
        self.reply(code, {"error": {"code": "http_error", "message": reason}})

    def end_headers(self):
        self.response_started = True
        super().end_headers()

    def reply(self, status, value=None, headers=None):
        data = (
            json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode("ascii")
            if value is not None
            else b""
        )
        self.send_response(status)
        if value is not None:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        if status != 204:
            self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        for key, val in (headers or {}).items():
            self.send_header(key, val)
        self.end_headers()
        self.close_connection = True
        if data and self.command != "HEAD":
            self.wfile.write(data)

    def raw_body(self):
        if self.headers.get_all("Transfer-Encoding"):
            raise invalid("Use Content-Length, not Transfer-Encoding")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) > 1:
            raise invalid("Multiple Content-Length headers")
        length = uint(lengths[0].strip(), "Content-Length") if lengths else 0
        if length > config.MAX_REQUEST_BYTES:
            raise APIError(
                413, "request_too_large", "Request body exceeds the configured limit"
            )
        try:
            raw = self.rfile.read(length)
        except TimeoutError as exc:
            raise APIError(
                408, "request_timeout", "Timed out while receiving the request body"
            ) from exc
        if len(raw) != length:
            raise invalid("Request body ended before Content-Length")
        return raw

    def target(self):
        try:
            url = urlsplit(self.path)
            if not url.path.startswith("/") or url.scheme or url.netloc or url.fragment:
                raise ValueError
            parts = [
                unquote(part, encoding="utf-8", errors="strict")
                for part in url.path[1:].split("/")
            ]
            if any(not part or any(c in part for c in "/\\\0") for part in parts):
                raise not_found("Route not found")
        except (UnicodeError, ValueError) as exc:
            raise invalid("Invalid URL or duplicate query parameters") from exc
        return parts, url.query

    @staticmethod
    def parse_query(raw):
        try:
            items = parse_qsl(
                raw, keep_blank_values=True, errors="strict", max_num_fields=16
            )
            query = dict(items)
            if len(items) != len(query):
                raise ValueError
        except (UnicodeError, ValueError) as exc:
            raise invalid("Invalid URL or duplicate query parameters") from exc
        return query

    def dispatch(self, method):
        try:
            self.route(method, *self.target())
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception as exc:
            if self.file_response_aborted:
                self.close_connection = True
            elif self.response_started:
                # A download that fails after its headers cannot send a second response.
                if self.server.should_log_request(self.client_address):
                    LOG.exception("Response interrupted: %s", self.operation)
                self.close_connection = True
            elif isinstance(exc, APIError):
                self.reply(exc.status, exc.response_payload())
            elif isinstance(exc, ValueError):  # Includes BadPath.
                self.reply(
                    400, {"error": {"code": "invalid_request", "message": str(exc)}}
                )
            elif isinstance(exc, (FileNotFoundError, NotADirectoryError)):
                self.reply(
                    404,
                    {
                        "error": {
                            "code": "not_found",
                            "message": "File or directory not found",
                        }
                    },
                )
            else:
                if self.server.should_log_request(self.client_address):
                    LOG.exception("Request failed: %s", self.operation)
                self.reply(
                    500,
                    {
                        "error": {
                            "code": "internal_error",
                            "message": "Internal runner error",
                        }
                    },
                )

    def route(self, method, parts, raw_query):
        key = self.route_key(parts)
        route = self.routes.get(key)
        if route is None:
            self.operation = "unknown route"
            raise not_found("Route not found")
        allowed, handler = route
        route_name = self.route_name(key)
        if method not in allowed:
            self.operation = f"unsupported method {route_name}"
            self.method_error(", ".join(allowed))
            return
        self.operation = f"{method} {route_name}"
        name = parts[1] if len(parts) > 1 else None
        extra = parts[3:4] if parts[0] == "projects" else []
        query = self.parse_query(raw_query)
        handler(self, method, name, query, *extra)

    def get_health(self, _method, _name, query):
        self.no_query(query)
        self.reply(200, health_snapshot(self.server.runner, self.server.cpu_sampler))

    def projects(self, _method, _name, query):
        self.no_query(query)
        self.reply(200, {"projects": self.server.runner.list_projects()})

    def project(self, method, name, query):
        self.no_query(query)
        runner = self.server.runner
        if method == "GET":
            self.reply(200, runner.get_project(name))
        elif method == "POST":
            raw = self.raw_body()
            self.reply(201, runner.create(name, raw))
        else:
            runner.delete_project(name)
            self.reply(204)

    def submit_start(
        self, scope: str, raw: bytes, start: Callable[[], tuple[int, dict]]
    ) -> tuple[int, dict]:
        keys = self.headers.get_all("Idempotency-Key", [])
        if not keys:
            return start()
        if len(keys) != 1 or not re.fullmatch(r"[A-Za-z0-9._~-]{1,128}", keys[0]):
            raise invalid(
                "Idempotency-Key must be a single 1–128 character URL-safe value"
            )
        return self.server.start_replay.submit(
            scope,
            keys[0],
            raw,
            start,
            log_errors=self.server.should_log_request(self.client_address),
        )

    def action(self, method, name, query):
        runner = self.server.runner
        if method == "GET":
            logs, options = task_query(query)
            self.reply(200, runner.get_action(name, *logs, **options))
        elif method == "POST":
            self.no_query(query)
            raw = self.raw_body()
            accepted_at = time.monotonic()
            self.reply(
                *self.submit_start(
                    f"action:{name.lower()}",
                    raw,
                    lambda: runner.start_action(name, raw, accepted_at),
                )
            )
        else:
            self.no_query(query)
            runner.cancel_action(name)
            self.reply(204)

    def project_files(self, _method, name, query):
        if query.keys() - {"path", "entry_offset", "entry_limit"}:
            raise invalid("Unexpected query parameter")
        relative = query.get("path", "")
        try:
            with self.server.runner.file_entry(
                name, relative, cancel_read=self.abort_file_response
            ) as entry:
                self.files(entry, relative, query)
        except OSError as exc:
            if not self.response_started and getattr(exc, "winerror", None) in (32, 33):
                raise APIError(409, "file_busy", "File or directory is in use") from exc
            raise

    def abort_file_response(self):
        self.file_response_aborted = True
        try:
            self.connection.shutdown(SHUT_RDWR)
        except OSError:
            pass  # The client may have already disconnected.

    def commands(self, method, name, query):
        runner = self.server.runner
        if method == "GET":
            status = query.pop("status", None)
            self.no_query(query)
            options = {}
            if status == "active":
                options["statuses"] = ACTIVE_TASK_STATUSES
            elif status in ACTIVE_TASK_STATUSES | TERMINAL_TASK_STATUSES:
                options["statuses"] = frozenset({status})
            elif status is not None:
                raise invalid(
                    "status must be active, preparing, running, cancelling, succeeded, failed, or cancelled"
                )
            self.reply(200, {"commands": runner.list_commands(name=name, **options)})
        else:
            self.no_query(query)
            raw = self.raw_body()
            accepted_at = time.monotonic()
            if name is None:
                scope = "command"
                start = lambda: runner.start_command(raw, accepted_at)
            else:
                project = runner.command_project(name)
                scope = project.command_scope
                start = lambda: runner.start_command(raw, accepted_at, project=project)
            status, result = self.submit_start(scope, raw, start)
            self.reply(status, result)

    def command_task(self, method, name, query, command_id=None):
        if command_id is None:
            command_id, name = name, None
        runner = self.server.runner
        if method == "GET":
            logs, options = task_query(query)
            self.reply(200, runner.get_command(command_id, *logs, name=name, **options))
        else:
            self.no_query(query)
            runner.delete_command(command_id, name=name)
            self.reply(204)

    def command_cancel(self, _method, name, query, command_id=None):
        if command_id is None:
            command_id, name = name, None
        self.no_query(query)
        if self.raw_body():
            raise invalid("Command cancellation does not accept a request body")
        self.server.runner.cancel_command(command_id, name=name)
        self.reply(204)

    routes: dict[
        tuple[str | None, ...], tuple[tuple[str, ...], Callable[..., None]]
    ] = {
        ("health",): (("GET",), get_health),
        ("projects",): (("GET",), projects),
        ("projects", None): (("GET", "POST", "DELETE"), project),
        ("projects", None, "actions"): (("GET", "POST", "DELETE"), action),
        ("projects", None, "files"): (("GET",), project_files),
        ("projects", None, "commands"): (("GET", "POST"), commands),
        ("projects", None, "commands", None): (("GET", "DELETE"), command_task),
        ("projects", None, "commands", None, "cancel"): (("POST",), command_cancel),
        ("commands",): (("GET", "POST"), commands),
        ("commands", None): (("GET", "DELETE"), command_task),
        ("commands", None, "cancel"): (("POST",), command_cancel),
    }

    @staticmethod
    def no_query(query):
        if query:
            raise invalid("Unexpected query parameters")

    def method_error(self, allow):
        self.reply(
            405,
            {"error": {"code": "method_not_allowed", "message": "Method not allowed"}},
            {"Allow": allow},
        )

    def files(self, entry, relative, query):
        paged = "entry_offset" in query or "entry_limit" in query
        if not entry.is_dir:
            if paged:
                raise invalid("entry_offset and entry_limit are only for directories")
            self.download(entry)
            return

        if paged:
            offset = uint(query.get("entry_offset", "0"), "entry_offset")
            limit = uint(query.get("entry_limit", "100"), "entry_limit")
            if not 1 <= limit <= 1000:
                raise invalid("entry_limit must be between 1 and 1000")
            result = directory_listing(entry, relative, offset=offset, limit=limit)
        else:
            result = directory_listing(entry, relative)
        self.reply(200, result)

    def download(self, entry):
        with entry.open_file() as file:
            size = os.fstat(file.fileno()).st_size
            ranges = self.headers.get_all("Range", [])
            header = ",".join(ranges) if ranges else None
            try:
                start, stop = range_bounds(header, size)
            except APIError as exc:
                self.reply(
                    416, {"error": exc.payload()}, {"Content-Range": f"bytes */{size}"}
                )
                return
            file.seek(start)
            self.send_response(206 if header is not None else 200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(stop - start))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            if header is not None:
                self.send_header("Content-Range", f"bytes {start}-{stop - 1}/{size}")
            self.end_headers()
            self.close_connection = True
            remaining = stop - start
            # On Windows, shutdown() in a different thread does not reliably
            # wake a socket already waiting for write readiness. Check for
            # cancellation between short writes, retaining a 30 s idle budget.
            self.connection.settimeout(0.25)
            idle_until = time.monotonic() + 30
            while remaining and not self.file_response_aborted:
                data = file.read(min(remaining, 65536))
                if not data:
                    return
                pending = memoryview(data)
                while pending and not self.file_response_aborted:
                    try:
                        sent = self.connection.send(pending)
                    except TimeoutError:
                        if time.monotonic() >= idle_until:
                            raise
                        continue
                    if sent == 0:
                        raise ConnectionResetError("Download connection closed")
                    pending = pending[sent:]
                    idle_until = time.monotonic() + 30
                remaining -= len(data)


def missing_dependencies() -> list[str]:
    required = {
        "Git for Windows (GIT)": config.GIT,
        "CMD (CMD)": config.CMD,
        "Windows PowerShell (POWERSHELL)": config.POWERSHELL,
        "Git Bash (BASH; bundled with Git for Windows)": config.BASH,
        **{
            f"Action interpreter {alias!r}": executable
            for alias, (executable, _options) in config.INTERPRETERS.items()
        },
    }
    missing = []
    for name, executable in required.items():
        if executable:
            path = Path(executable)
            if path.is_absolute() and path.is_file():
                continue
        missing.append(f"{name}: {executable or 'not found'}")
    return missing


def main() -> None:
    parser = argparse.ArgumentParser(description="WinRunner HTTP compute service")
    parser.add_argument("--nogui", action="store_true", help="run without Tkinter")
    args = parser.parse_args()
    if sys.platform != "win32":
        sys.exit("WinRunner only supports Windows")
    token = config.TOKEN
    if (
        not isinstance(token, str)
        or not token
        or token == "123456"
        or any(not 33 <= ord(c) <= 126 for c in token)
    ):
        sys.exit(
            "Set TOKEN in winrunner/config.py to a non-placeholder ASCII token without spaces"
        )
    with service_logging(LOG_FILE, token):
        missing = missing_dependencies()
        if missing:
            for item in missing:
                LOG.error("Required executable missing: %s", item)
            sys.exit(1)
        try:
            serve(token, nogui=args.nogui)
        except Exception:
            LOG.exception("WinRunner stopped due to an error")
            sys.exit(1)


def serve(token: str, *, nogui: bool) -> None:
    with HTTPServer((config.HOST, config.PORT), HTTPHandler) as server:
        server.token = token.encode("ascii")
        server.cpu_sampler = CpuSampler()
        server.runner = Runner(config.DATA_DIR)
        host, port = cast(tuple[str, int], server.server_address)  # IPv4 listener
        try:
            server.cpu_sampler.start()
            LOG.info("WinRunner %s listening on http://%s:%s", __version__, host, port)
            if nogui:
                server.serve_forever()
            else:
                serve_with_gui(server)
        except KeyboardInterrupt:
            pass
        finally:
            LOG.info("WinRunner stopping")
            try:
                # HTTP no longer accepts work. Keep the process (and its data
                # lease) alive while an incomplete shutdown is retried.
                while True:
                    try:
                        server.runner.close()
                        break
                    except ShutdownIncomplete as exc:
                        LOG.warning("%s; retrying cleanup", exc)
                        time.sleep(1)
            finally:
                server.cpu_sampler.close()


def serve_with_gui(server: HTTPServer) -> None:
    import tkinter

    from .winrunner_desktop import DesktopRunner
    from .winrunner_gui import (
        LOG_READ,
        Response,
        Snapshot,
        Target,
        View,
        read_view,
        run_integrated,
    )

    runner = server.runner

    def list_commands(name: str) -> Response:
        try:
            return Response({"commands": runner.list_commands(name=name)})
        except APIError as exc:
            return Response(error=str(exc), status=exc.status)

    def get_task(target: Target, offsets: dict[str, int] | None) -> Response:
        try:
            options = {"include_input": True} if offsets is not None else {}
            if target.command is None:
                return Response(
                    runner.get_action(
                        target.project, offsets, LOG_READ, include_input=True
                    )
                )
            return Response(
                runner.get_command(
                    target.command, offsets, LOG_READ, name=target.project, **options
                )
            )
        except APIError as exc:
            return Response(error=str(exc), status=exc.status)

    def snapshot(view: View) -> Snapshot:
        health = Response(health_snapshot(runner, server.cpu_sampler))
        # The selected task and its project identity must refer to the same
        # generation; HTTP may delete and recreate a project at any time.
        with runner.lock:
            return Snapshot(
                health,
                Response({"projects": runner.list_projects(include_scope=True)}),
                Response({"commands": runner.list_commands()}),
                selected=read_view(view, list_commands, get_task),
            )

    errors: list[Exception] = []

    def serve_http() -> None:
        try:
            server.serve_forever(poll_interval=0.1)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=serve_http, name="winrunner-http")
    stopping = False

    def request_stop(_signum: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True

    previous = signal.signal(signal.SIGINT, request_stop)
    try:
        worker.start()
        if not stopping:
            run_integrated(
                snapshot,
                lambda: not stopping and worker.is_alive(),
                desktop=DesktopRunner(runner, server.start_replay),
            )
    except tkinter.TclError as exc:
        LOG.error("Cannot open Tkinter window; use --nogui on headless hosts")
        raise RuntimeError("Tkinter window failed") from exc
    finally:
        try:
            if worker.ident is not None:
                server.shutdown()
                worker.join()
        finally:
            signal.signal(signal.SIGINT, previous)
    if errors:
        raise errors[0]
