"""Call the service running in this container, starting it first if needed.

The platform's only way in: the service listens on 127.0.0.1 and nothing
outside the container can reach it, so the platform runs this script there.
One JSON request arrives base64-encoded as the first argument::

    {"method": "GET", "path": "/courses", "query": "", "body": null,
     "headers": {"x-manor-run": "..."}, "timeout": 30}

One JSON line comes back on standard output: ``{"ok": true, "status": 200,
"body": ...}``, or ``{"ok": false, "code": ..., "message": ..., "log": ...}``
when the service could not be reached at all. Standard library only.
"""
import base64
import fcntl
import http.client
import json
import os
import subprocess
import sys
import time

PORT = int(os.environ.get("PORT", "8000"))
STATE = os.environ.get("MANOR_SERVICE_STATE", "/tmp")
START_SECONDS = 30
MAX_RESPONSE_BYTES = 200_000


def _request(method, path, body=None, headers=None, timeout=30):
    connection = http.client.HTTPConnection("127.0.0.1", PORT, timeout=timeout)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.read(MAX_RESPONSE_BYTES + 1)
    finally:
        connection.close()


def _healthy():
    try:
        return _request("GET", "/healthz", timeout=5)[0] == 200
    except OSError:
        return False


def _listening():
    try:
        _request("GET", "/healthz", timeout=5)
        return True
    except ConnectionRefusedError:
        return False
    except OSError:
        return True


def _output_tail():
    """What the service said while starting: its own output, then its newest log lines."""
    parts = []
    for path in (os.path.join(STATE, "manor-service.out"), os.environ.get("MANOR_SERVICE_LOG")):
        if not path:
            continue
        try:
            with open(path, errors="replace") as handle:
                parts.append(handle.read()[-3000:])
        except OSError:
            continue
    return "\n".join(part for part in parts if part.strip())[-4000:]


def _driver_missing():
    try:
        with open(os.path.join(STATE, "manor-service.out"), errors="replace") as handle:
            return "No module named 'psycopg2'" in handle.read()
    except OSError:
        return False


def _install_driver():
    """An image without the database driver gets it once per container (slow, but it works)."""
    driver = os.environ.get("MANOR_SERVICE_DRIVER")
    if not driver:
        return False
    done = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--user", "--quiet", driver],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=180,
    )
    return done.returncode == 0


def ensure_running():
    """None once the service answers, else why it does not."""
    if _listening():
        return None
    with open(os.path.join(STATE, "manor-service.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # two calls at once start it once
        if _listening():
            return None
        problem = _start()
        if problem and problem["code"] == "service_exited" and _driver_missing() and _install_driver():
            problem = _start()
        return problem


def _start():
    """Start the service and wait until it is healthy; None, or why not."""
    with open(os.path.join(STATE, "manor-service.out"), "w") as out:
        process = subprocess.Popen(
            [sys.executable, "manor_service.py"], stdin=subprocess.DEVNULL, stdout=out,
            stderr=subprocess.STDOUT, start_new_session=True, close_fds=True,
        )
    with open(os.path.join(STATE, "manor-service.pid"), "w") as pid:
        pid.write(str(process.pid))
    deadline = time.time() + START_SECONDS
    while time.time() < deadline:
        if process.poll() is not None:
            return {"code": "service_exited", "message": "The service stopped while starting.", "log": _output_tail()}
        if _healthy():
            return None
        time.sleep(0.05)
    return {"code": "service_unhealthy", "message": "The service did not become healthy.", "log": _output_tail()}


def main():
    request = json.loads(base64.b64decode(sys.argv[1]))
    problem = ensure_running()
    if problem:
        return {"ok": False, **problem}
    if request.get("check"):
        if _healthy():
            return {"ok": True, "status": 200, "body": None}
        return {"ok": False, "code": "service_unhealthy", "message": "The service is not healthy.", "log": _output_tail()}
    path = request["path"] + (f"?{request['query']}" if request.get("query") else "")
    body = None if request.get("body") is None else json.dumps(request["body"]).encode()
    headers = {"Content-Type": "application/json", **(request.get("headers") or {})}
    try:
        status, raw = _request(request["method"], path, body, headers, timeout=float(request.get("timeout") or 30))
    except TimeoutError:
        return {"ok": False, "code": "service_timeout", "message": "The service did not answer in time."}
    except (OSError, http.client.HTTPException) as error:
        return {"ok": False, "code": "service_unreachable", "message": f"The service did not answer: {error!r}"}
    if len(raw) > MAX_RESPONSE_BYTES:
        return {"ok": False, "code": "response_too_large", "message": "The service's answer is too large."}
    try:
        answer = json.loads(raw) if raw else None
    except ValueError:
        answer = raw.decode("utf-8", "replace")
    return {"ok": True, "status": status, "body": answer}


MAX_LOG_LINES = 300
MAX_LOG_BYTES = 64_000


def new_log_lines():
    """The log lines written since the last call took its share, each handed out once.

    The platform keeps them, so they outlive this container. A lock keeps two
    calls at once from both taking the same lines.
    """
    path = os.environ.get("MANOR_SERVICE_LOG")
    if not path:
        return []
    with open(os.path.join(STATE, "manor-log.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        marker = os.path.join(STATE, "manor-log.offset")
        try:
            offset = int(open(marker).read() or 0)
        except (OSError, ValueError):
            offset = 0
        try:
            size = os.path.getsize(path)
        except OSError:
            return []
        if size < offset:
            offset = 0  # the log was rotated: start from the top of the new file
        with open(path, "rb") as handle:
            handle.seek(offset)
            chunk = handle.read(MAX_LOG_BYTES)
        complete = chunk[: chunk.rfind(b"\n") + 1]  # never hand out half a line
        with open(marker, "w") as out:
            out.write(str(offset + len(complete)))
    lines = []
    for raw in complete.decode("utf-8", "replace").splitlines()[:MAX_LOG_LINES]:
        try:
            lines.append(json.loads(raw))
        except ValueError:
            continue
    return lines


if __name__ == "__main__":
    answer = main()
    try:
        answer["log_lines"] = new_log_lines()
    except OSError:
        answer["log_lines"] = []
    print(json.dumps(answer, default=str))
