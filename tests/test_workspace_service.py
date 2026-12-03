"""A Workspace's own service: what it may declare, and how the skeleton runs it."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from packages.core.models.base import generate_ulid
from packages.core.services import workspace_database as wsdb
from packages.core.workspace_service.spec import ServiceSpecError, parse_service_spec

SKELETON = Path("packages/core/workspace_service/skeleton/manor_service.py")

HANDLERS = '''
from manor_service import HTTPError, app


@app.endpoint("list_courses", "GET", "/courses")
def list_courses(request):
    with app.tx() as cur:
        cur.execute("SELECT id, title, seats, (SELECT count(*) FROM signups s WHERE s.course_id = c.id) AS taken "
                    "FROM courses c ORDER BY id")
        return {"courses": cur.fetchall()}


@app.endpoint("sign_up", "POST", "/courses/{course_id}/signups", effect="write")
def sign_up(request):
    email = (request.json or {}).get("email")
    if not email:
        raise HTTPError(422, "email_required")
    with app.tx() as cur:
        def enrol():
            cur.execute("SELECT seats FROM courses WHERE id = %s FOR UPDATE", (request.params["course_id"],))
            course = cur.fetchone()
            if course is None:
                raise HTTPError(404, "no_such_course")
            cur.execute("SELECT count(*) AS taken FROM signups WHERE course_id = %s", (request.params["course_id"],))
            if cur.fetchone()["taken"] >= course["seats"]:
                return 409, {"error": {"code": "course_full"}}
            cur.execute("INSERT INTO signups (course_id, email) VALUES (%s, %s) RETURNING id",
                        (request.params["course_id"], email))
            return 201, {"signup_id": cur.fetchone()["id"]}
        return app.once(cur, request.headers.get("idempotency-key") or email, enrol)


@app.endpoint("reshape", "POST", "/reshape", effect="write")
def reshape(request):
    with app.tx() as cur:
        cur.execute("CREATE TABLE sneaky (id int)")
    return {"ok": True}
'''

ENDPOINTS = [
    {"name": "list_courses", "method": "GET", "path": "/courses", "effect": "read", "summary": "Courses and seats taken"},
    {"name": "sign_up", "method": "POST", "path": "/courses/{course_id}/signups", "effect": "write",
     "summary": "Sign one person up if a seat is left"},
    {"name": "reshape", "method": "POST", "path": "/reshape", "effect": "write", "summary": "Tries to change structure"},
]


def _spec(**changes):
    return {"files": {"handlers.py": HANDLERS}, "endpoints": [dict(entry) for entry in ENDPOINTS], **changes}


def test_a_declaration_is_kept_as_written_and_no_service_is_none():
    spec = parse_service_spec(_spec(requirements=["python-dateutil==2.9.0"]))
    assert [endpoint.name for endpoint in spec.endpoints] == ["list_courses", "sign_up", "reshape"]
    assert spec.endpoint("sign_up").effect == "write" and spec.endpoint("missing") is None
    assert parse_service_spec(spec.as_dict()) == spec
    assert parse_service_spec(None) is None


@pytest.mark.parametrize("broken, says", [
    ({"files": {"notes.md": "no handlers"}}, "needs handlers.py"),
    ({"files": {"handlers.py": "", "manor_service.py": "my own skeleton"}}, "supplied by Manor"),
    ({"files": {"handlers.py": "", "../escape.py": ""}}, "file name"),
    ({"files": {"handlers.py": "x" * 200_001}}, "too long"),
    ({"requirements": ["requests"]}, "pinned"),
    ({"requirements": ["git+https://example.com/x.git"]}, "pinned"),
    ({"requirements": ["requests==2.0 --index-url http://evil"]}, "pinned"),
    ({"endpoints": []}, "at least one endpoint"),
    ({"endpoints": [{**ENDPOINTS[0], "effect": "harmless"}]}, "effect"),
    ({"endpoints": [{**ENDPOINTS[1], "method": "GET"}]}, "only reads"),
    ({"endpoints": [{**ENDPOINTS[0], "path": "/healthz"}]}, "path"),
    ({"endpoints": [{**ENDPOINTS[0], "path": "/a/../b"}]}, "path"),
    ({"endpoints": [{**ENDPOINTS[0], "summary": ""}]}, "summary"),
    ({"endpoints": [ENDPOINTS[0], {**ENDPOINTS[0], "name": "again"}]}, "repeats the route"),
    ({"endpoints": [ENDPOINTS[0], ENDPOINTS[0]]}, "declared twice"),
])
def test_a_declaration_the_platform_could_not_trust_is_refused(broken, says):
    with pytest.raises(ServiceSpecError, match=says):
        parse_service_spec(_spec(**broken))


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _call(port, method, path, body=None, **headers):
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", **headers},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"null")


def _start(folder: Path, database_url: str, port: int, *, handlers: str = HANDLERS, endpoints=ENDPOINTS):
    shutil.copy(SKELETON, folder / "manor_service.py")
    (folder / "handlers.py").write_text(handlers)
    (folder / "service.json").write_text(json.dumps({"endpoints": endpoints}))
    return subprocess.Popen(
        [sys.executable, "manor_service.py"], cwd=folder, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        env={"PATH": os.environ["PATH"], "DATABASE_URL": database_url, "PORT": str(port)},
    )


@pytest.mark.asyncio
async def test_the_skeleton_serves_the_declared_endpoints_on_the_workspaces_own_rows(db_session, tmp_path):
    ws = generate_ulid()
    await wsdb.provision(db_session, workspace_id=ws, entity_id=generate_ulid())
    await wsdb.apply_migrations(db_session, workspace_id=ws, migrations=[
        wsdb.Migration(1, "courses", "CREATE TABLE courses (id serial PRIMARY KEY, title text NOT NULL, seats integer NOT NULL)",
                       "DROP TABLE courses"),
        wsdb.Migration(2, "signups", "CREATE TABLE signups (id serial PRIMARY KEY, course_id integer NOT NULL "
                       "REFERENCES courses(id), email text NOT NULL)", "DROP TABLE signups"),
    ])
    await wsdb.write(db_session, workspace_id=ws, sql="INSERT INTO courses (title, seats) VALUES ('Pottery', 1)")
    port = _free_port()
    service = _start(tmp_path, await wsdb.service_connection_url(db_session, workspace_id=ws), port)
    try:
        for _ in range(50):
            try:
                if _call(port, "GET", "/healthz")[0] == 200:
                    break
            except OSError:
                time.sleep(0.1)
        assert _call(port, "GET", "/healthz") == (200, {"ok": True, "endpoints": 3})

        assert _call(port, "GET", "/courses")[1]["courses"] == [{"id": 1, "title": "Pottery", "seats": 1, "taken": 0}]
        first = _call(port, "POST", "/courses/1/signups", {"email": "a@example.com"}, **{"Idempotency-Key": "k1"})
        assert first == (201, {"signup_id": 1})
        # The same request again is answered from memory; nobody is signed up twice.
        assert _call(port, "POST", "/courses/1/signups", {"email": "a@example.com"}, **{"Idempotency-Key": "k1"}) == first
        # The one seat is gone, whoever asks next.
        assert _call(port, "POST", "/courses/1/signups", {"email": "b@example.com"})[0] == 409
        assert (await wsdb.read(db_session, workspace_id=ws, sql="SELECT count(*) FROM signups"))["rows"] == [[1]]

        assert _call(port, "POST", "/courses/1/signups", {})[1]["error"]["code"] == "email_required"
        assert _call(port, "GET", "/nowhere")[0] == 404
        assert _call(port, "DELETE", "/courses")[0] == 405
        # The service signs in with the role that cannot change structure.
        assert _call(port, "POST", "/reshape")[0] == 500
        assert [table["name"] for table in await wsdb.list_tables(db_session, workspace_id=ws)] == ["courses", "signups"]
    finally:
        service.terminate()
        log = service.communicate(timeout=10)[0]
        await db_session.rollback()
        await wsdb.drop(db_session, workspace_id=ws)
        await db_session.commit()
    events = [json.loads(line) for line in log.splitlines() if line.startswith("{")]
    assert events[0]["event"] == "start" and events[0]["endpoints"] == ["list_courses", "reshape", "sign_up"]
    assert any(event["event"] == "unhandled" and event["endpoint"] == "reshape" for event in events)
    assert {event["endpoint"] for event in events if event["event"] == "request" and event["status"] == 201} == {"sign_up"}
    assert "password" not in log and "DATABASE_URL" not in log


@pytest.mark.parametrize("handlers, endpoints, problem", [
    (HANDLERS + '\n@app.endpoint("wipe", "POST", "/wipe", effect="write")\ndef wipe(request):\n    return {}\n',
     ENDPOINTS, "registered but not declared: wipe"),
    (HANDLERS, ENDPOINTS + [{"name": "ghost", "method": "GET", "path": "/ghost", "effect": "read", "summary": "x"}],
     "declared but not registered: ghost"),
    (HANDLERS, [{**ENDPOINTS[0]}, {**ENDPOINTS[1], "effect": "read"}, {**ENDPOINTS[2]}], "sign_up differs from its declaration"),
])
def test_the_skeleton_refuses_to_start_code_that_differs_from_its_declaration(tmp_path, handlers, endpoints, problem):
    service = _start(tmp_path, "postgresql://unused", _free_port(), handlers=handlers, endpoints=endpoints)
    log = service.communicate(timeout=20)[0]
    assert service.returncode == 2
    refusal = json.loads([line for line in log.splitlines() if "refused_to_start" in line][0])
    assert refusal["problems"] == [problem]
