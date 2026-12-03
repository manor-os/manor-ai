"""The skeleton a Workspace's own service runs on.

This file is copied next to the Workspace's ``handlers.py`` and started as
``python manor_service.py serve``. The Workspace's code only registers
handlers; everything that tends to go wrong lives here: the HTTP server, the
database connections and transactions, doing a thing once, and logging.

Contract with the platform:

* listens on 127.0.0.1 only, on ``PORT``; nothing outside its own container
  can reach it, so every call comes from the platform;
* ``DATABASE_URL`` is this Workspace's own database, signed in as the role
  that can read and change rows and cannot change structure;
* the endpoints registered must be exactly the ones declared in
  ``service.json``; otherwise it refuses to start;
* one JSON line per event on standard output;
* keeps nothing on disk and may be stopped at any moment.

Standard library plus psycopg2 only.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.parse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg2
import psycopg2.extras
import psycopg2.pool

IDEMPOTENCY_TABLE = "_manor_idempotency"
EFFECTS = ("read", "write", "external")


class HTTPError(Exception):
    """Raise from a handler to answer with this status and code."""

    def __init__(self, status, code, message=""):
        super().__init__(message or code)
        self.status, self.code, self.message = status, code, message or code


class Request:
    def __init__(self, params, query, headers, body):
        self.params, self.query, self.headers, self.json = params, query, headers, body


class _SlowCursor:
    """Rehearsal only: pause after every statement, so a race that needs bad
    luck in production happens every time."""

    def __init__(self, cursor, milliseconds):
        self._cursor, self._milliseconds = cursor, milliseconds

    def execute(self, *args, **kwargs):
        import random

        result = self._cursor.execute(*args, **kwargs)
        time.sleep(random.uniform(0, self._milliseconds) / 1000)
        return result

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class App:
    def __init__(self):
        self.endpoints = {}  # name -> (method, pattern, path, effect, handler)
        self._pool = None
        self._pool_lock = threading.Lock()
        # A request waits for a connection instead of failing when all are busy.
        self._slots = threading.BoundedSemaphore(6)

    def endpoint(self, name, method, path, effect="read"):
        """Register a handler. ``effect`` says what calling it does: ``read``
        changes nothing, ``write`` changes this Workspace's own data,
        ``external`` reaches outside (sends, charges, posts)."""
        if effect not in EFFECTS:
            raise ValueError(f"effect must be one of {EFFECTS}")
        pattern = re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", path) + "$")

        def register(handler):
            if name in self.endpoints:
                raise ValueError(f"endpoint {name!r} is registered twice")
            self.endpoints[name] = (method.upper(), pattern, path, effect, handler)
            return handler

        return register

    def _connections(self):
        with self._pool_lock:
            if self._pool is None:
                self._pool = psycopg2.pool.ThreadedConnectionPool(1, 6, os.environ["DATABASE_URL"])
            return self._pool

    @contextmanager
    def tx(self):
        """One transaction: commits when the block ends, rolls back if it raises."""
        pool = self._connections()
        with self._slots:
            connection = pool.getconn()
            try:
                with connection.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cursor:
                    slow = float(os.environ.get("REHEARSAL_SLOW_MS") or 0)
                    yield _SlowCursor(cursor, slow) if slow else cursor
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
            finally:
                pool.putconn(connection)

    def once(self, cursor, key, action):
        """Run ``action() -> (status, body)`` once per ``key``; the same key
        again gets the first answer back and nothing runs twice."""
        cursor.execute(
            f"INSERT INTO {IDEMPOTENCY_TABLE} (key) VALUES (%s) ON CONFLICT DO NOTHING RETURNING key", (key,)
        )
        if cursor.fetchone() is None:
            cursor.execute(f"SELECT status, body FROM {IDEMPOTENCY_TABLE} WHERE key = %s", (key,))
            row = cursor.fetchone()
            return row["status"], row["body"]
        status, body = action()
        stored = json.dumps(body, default=str)
        cursor.execute(
            f"UPDATE {IDEMPOTENCY_TABLE} SET status = %s, body = %s WHERE key = %s", (status, stored, key)
        )
        return status, json.loads(stored)

    def log(self, event, **fields):
        _write_log(json.dumps({"ts": round(time.time(), 3), "event": event, **fields}, default=str))


LOG_FILE = os.environ.get("MANOR_SERVICE_LOG")
LOG_MAX_BYTES = 2_000_000
_log_lock = threading.Lock()


def _write_log(line):
    """Never raises: a service must not fail because its log could not be written."""
    try:
        if not LOG_FILE:
            print(line, file=sys.__stdout__, flush=True)
            return
        with _log_lock:
            # Keep the newest two files, so the log cannot fill the container.
            if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > LOG_MAX_BYTES:
                os.replace(LOG_FILE, LOG_FILE + ".1")
            with open(LOG_FILE, "a") as handle:
                handle.write(line + "\n")
    except OSError:
        pass


class _Printed:
    """What the Workspace's code prints, kept as log lines."""

    def write(self, text):
        text = text.rstrip()
        if text:
            app.log("print", text=text[:2000])
        return len(text)

    def flush(self):
        pass


app = App()


def declared_endpoints(path="service.json"):
    with open(path) as handle:
        return {entry["name"]: entry for entry in json.load(handle).get("endpoints", [])}


def check_against_declaration(declared):
    """The registered endpoints must be the declared ones, no more and no fewer:
    the platform decides who may call what from the declaration alone."""
    problems = []
    for name in sorted(set(declared) - set(app.endpoints)):
        problems.append(f"declared but not registered: {name}")
    for name, (method, _pattern, path, effect, _handler) in sorted(app.endpoints.items()):
        entry = declared.get(name)
        if entry is None:
            problems.append(f"registered but not declared: {name}")
        elif (entry["method"].upper(), entry["path"], entry["effect"]) != (method, path, effect):
            problems.append(f"{name} differs from its declaration")
    return problems


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, status, body):
        raw = b"" if status == 204 else json.dumps(body, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _handle(self):
        started = time.time()
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = {key: values[-1] for key, values in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}
        headers = {key.lower(): value for key, value in self.headers.items()}
        length = int(headers.get("content-length") or 0)
        raw = self.rfile.read(length) if length else b""
        name = None
        status, body = 500, {"error": {"code": "internal", "message": "internal error"}}
        try:
            try:
                payload = json.loads(raw) if raw else None
            except ValueError:
                raise HTTPError(422, "invalid", "body is not JSON") from None
            if path == "/healthz":
                with app.tx() as cursor:
                    cursor.execute("SELECT 1")
                status, body = 200, {"ok": True, "endpoints": len(app.endpoints)}
            else:
                # A literal path wins over one with a placeholder, whatever the order of registration.
                matches = sorted(
                    (
                        (len(match.groupdict()), endpoint_name, method, handler, match)
                        for endpoint_name, (method, pattern, _path, _effect, handler) in app.endpoints.items()
                        for match in [pattern.match(path)] if match
                    ),
                    key=lambda found: found[0],
                )
                here = [found for found in matches if found[2] == self.command]
                if not here:
                    raise HTTPError(405 if matches else 404, "method_not_allowed" if matches else "not_found")
                _, name, _, handler, match = here[0]
                # The platform percent-encodes each path value; a handler gets it back as written.
                params = {key: urllib.parse.unquote(value) for key, value in match.groupdict().items()}
                result = handler(Request(params, query, headers, payload))
                status, body = result if isinstance(result, tuple) else (200, result)
        except HTTPError as error:
            status, body = error.status, {"error": {"code": error.code, "message": error.message}}
        except Exception as error:  # noqa: BLE001 - the caller gets a plain 500; the cause goes to the log
            app.log("unhandled", endpoint=name, path=path, error=repr(error))
        if path == "/healthz":
            self._send(status, body)
            return
        app.log(
            "request", endpoint=name, method=self.command, path=path, status=status,
            ms=round((time.time() - started) * 1000, 1), run=headers.get("x-manor-run"),
        )
        self._send(status, body)

    do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _handle


def serve():
    import handlers  # noqa: F401 - the Workspace's code registers its endpoints on import

    problems = check_against_declaration(declared_endpoints())
    if problems:
        app.log("refused_to_start", problems=problems)
        raise SystemExit(2)
    port = int(os.environ.get("PORT", "8000"))
    app.log("start", endpoints=sorted(app.endpoints))
    sys.stdout = _Printed()
    ThreadingHTTPServer(("127.0.0.1", port), _Handler).serve_forever()


if __name__ == "__main__":
    # ``python manor_service.py`` loads this file as __main__, while handlers
    # import ``manor_service``; re-enter by name so both see the same ``app``.
    import manor_service

    manor_service.serve()
