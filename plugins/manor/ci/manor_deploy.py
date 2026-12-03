#!/usr/bin/env python3
"""Deploy a Workspace's Blueprint file to Manor from CI, or check it on a pull request.

Standard library only, so any CI runner with Python 3.9+ can run it. It calls
the Manor MCP endpoint with an access key limited to the one Workspace:
``create_upload``, a PUT of the file, then ``deploy_workspace``.

Environment:
  MANOR_URL           Your Manor address, e.g. https://app.manor.ai
  MANOR_ACCESS_KEY    An access key limited to the Workspace (keep it a CI secret)
  MANOR_WORKSPACE_ID  The Workspace to deploy to
  MANOR_RELEASE_NOTES Optional; used when --notes is not given

Usage:
  manor_deploy.py blueprint.json            publish and update the Workspace
  manor_deploy.py blueprint.json --check    publish nothing, change nothing: rehearse only
  manor_deploy.py blueprint.json --adopt    the first deploy of a Workspace that has no package yet
  manor_deploy.py --server manor-server.json
                                            build this commit as the Workspace's independent server and
                                            release it (rehearsed on a copy of the data first). The file holds
                                            the release settings: port, health_path, migrate_command, outbound,
                                            scenarios, memory, cpus, models. The commit is GITHUB_REPOSITORY at
                                            GITHUB_SHA, or --repo and --sha.

Exit status 0 when deployed (or, with --check, when the check passed); 1 when
Manor refused, with the stage and reason printed; 2 for a usage or connection
problem. The key is never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any

TIMEOUT_SECONDS = 900  # a deploy rehearses on a copy of the data first and can take minutes
SERVER_WAIT_SECONDS = 45 * 60  # a server build (up to 15 minutes) then its release
POLL_SECONDS = 5


class Refused(Exception):
    """Manor answered and said no; ``detail`` is what it said."""

    def __init__(self, detail: Any):
        super().__init__("refused")
        self.detail = detail


def _post_json(url: str, body: dict, key: str) -> dict:
    request = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                 "Accept": "application/json", "User-Agent": "manor-deploy"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise SystemExit("Manor refused the access key: check MANOR_ACCESS_KEY and that it is "
                             "limited to this Workspace and not revoked or expired.") from None
        raise SystemExit(f"Manor answered HTTP {error.code} at {url}") from None
    except urllib.error.URLError as error:
        raise SystemExit(f"Could not reach Manor at {url}: {error.reason}") from None


def call_tool(base: str, key: str, name: str, arguments: dict) -> Any:
    reply = _post_json(f"{base}/api/v1/mcp", {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments},
    }, key)
    if "error" in reply:
        raise SystemExit(f"{name}: {reply['error'].get('message')}")
    result = reply["result"]
    text = result["content"][0]["text"]
    try:
        value = json.loads(text)
    except ValueError:
        value = text
    if result.get("isError"):
        raise Refused(value)
    return value


def upload(base: str, key: str, path: str) -> str:
    slot = call_tool(base, key, "create_upload", {
        "filename": os.path.basename(path),
        "content_type": "application/json" if path.endswith(".json") else "application/octet-stream",
    })
    with open(path, "rb") as handle:
        data = handle.read()
    request = urllib.request.Request(slot["upload_url"], data=data, method="PUT",
                                     headers={"User-Agent": "manor-deploy"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS):
            pass
    except urllib.error.URLError as error:
        raise SystemExit(f"Could not send {path} to Manor: {getattr(error, 'reason', error)}") from None
    return slot["upload_id"]


def _failed_step(rehearsal: Any) -> str | None:
    """The first step that failed in a rehearsal report, as one line."""
    if not isinstance(rehearsal, dict):
        return None
    steps = rehearsal.get("steps") or (rehearsal.get("rehearsal") or {}).get("steps") or []
    failed = next((step for step in steps if not step.get("ok")), None)
    return f"{failed['name']}: {failed.get('detail') or ''}".strip() if failed else None


def describe_refusal(detail: Any) -> list[str]:
    if not isinstance(detail, dict):
        return [str(detail)]
    lines = [f"Stopped at: {detail.get('stage') or 'unknown'}"]
    error = detail.get("error")
    if isinstance(error, dict):
        lines.append(f"Reason: {error.get('message') or error.get('code') or json.dumps(error, ensure_ascii=False)}")
        step = _failed_step(error.get("rehearsal"))
        if step:
            lines.append(f"Failed step on the copy of the data: {step}")
        if error.get("reason"):
            lines.append(f"Needs a person: {error['reason']}")
    elif error:
        lines.append(f"Reason: {error}")
    step = _failed_step(detail.get("rehearsal"))
    if step:
        lines.append(f"Failed step on the copy of the data: {step}")
    release = detail.get("release") or {}
    if release.get("version") and not detail.get("check_only"):
        lines.append(f"Release {release['version']} is published; the Workspace shows it as an update "
                     "and was not changed.")
    return lines


def describe_success(result: dict) -> list[str]:
    release = result.get("release") or {}
    if result.get("check_only"):
        rehearsal = result.get("rehearsal")
        lines = [f"Check passed. This file would be release {release.get('version')}"
                 f"{' (no change)' if release.get('would_publish') is False else ''}."]
        if isinstance(rehearsal, dict):
            lines.append(rehearsal.get("summary") or "Rehearsal passed.")
        else:
            lines.append("No database structure or service in the file: nothing to rehearse.")
        return lines
    applied = result.get("applied") or {}
    updated = [item.get("key") for item in applied.get("updated") or []]
    kept = applied.get("kept_yours") or []
    lines = [f"Deployed release {release.get('version')}."]
    lines.append(f"Updated: {', '.join(updated)}" if updated else "Nothing in the Workspace needed to change.")
    if kept:
        lines.append(f"Kept the Workspace's own edits: {', '.join(kept)}")
    return lines


def _summary(lines: list[str], ok: bool) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(f"### Manor deploy {'✅' if ok else '❌'}\n\n" + "".join(f"- {line}\n" for line in lines) + "\n")


def deploy_server(base: str, key: str, workspace_id: str, settings_path: str, repo: str, sha: str,
                  *, sleep=None, clock=None) -> tuple[bool, list[str]]:
    """Build the commit as the Workspace's server and release it; whether it was released, and what to say."""
    import time

    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    with open(settings_path, encoding="utf-8") as handle:
        settings = json.load(handle)
    if not isinstance(settings, dict):
        raise SystemExit(f"{settings_path} must hold the release settings (an object).")
    build = call_tool(base, key, "build_workspace_server", {
        "workspace_id": workspace_id, "source": {"kind": "github", "repo": repo, "ref": sha},
        "release": settings,
    })
    build_id = build["build_id"]
    deadline = clock() + SERVER_WAIT_SECONDS
    while True:
        build = call_tool(base, key, "get_workspace_server_build", {"workspace_id": workspace_id, "build_id": build_id})
        outcome = (build.get("release_plan") or {}).get("outcome")
        if build.get("status") == "failed":
            lines = [f"Stage: build of {repo}@{sha[:12]}", f"Reason: {build.get('error') or build.get('error_code')}"]
            refused = [d.get("host") for d in build.get("refused") or [] if isinstance(d, dict)]
            if refused:
                lines.append("Refused: " + ", ".join(sorted(set(filter(None, refused)))))
            return False, lines
        if build.get("status") == "succeeded" and outcome:
            if "released" in outcome:
                return True, [f"Built {repo}@{sha[:12]} and released it as server version {outcome['released']}."]
            return False, [f"Stage: release of build {build_id}", f"Reason: {outcome.get('message') or outcome.get('error')}",
                           "The version in use keeps serving."]
        if clock() > deadline:
            raise SystemExit(f"Build {build_id} did not finish in {SERVER_WAIT_SECONDS // 60} minutes; "
                             "check it in Manor (get_workspace_server_build).")
        sleep(POLL_SECONDS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deploy a Blueprint file, or a server, to a Manor Workspace.")
    parser.add_argument("blueprint", nargs="?", help="The Workspace's Blueprint file (.json payload or .manor package).")
    parser.add_argument("--server", metavar="SETTINGS_JSON",
                        help="Build this commit as the Workspace's server and release it with these release settings.")
    parser.add_argument("--repo", help="owner/name to build with --server (default: GITHUB_REPOSITORY).")
    parser.add_argument("--sha", help="The commit to build with --server (default: GITHUB_SHA).")
    parser.add_argument("--check", action="store_true", help="Publish nothing and change nothing; rehearse only.")
    parser.add_argument("--adopt", action="store_true", help="First deploy of a Workspace that has no package yet.")
    parser.add_argument("--notes", help="Release notes (default: MANOR_RELEASE_NOTES).")
    args = parser.parse_args(argv)

    missing = [name for name in ("MANOR_URL", "MANOR_ACCESS_KEY", "MANOR_WORKSPACE_ID") if not os.environ.get(name)]
    if missing:
        print(f"Set {', '.join(missing)}.", file=sys.stderr)
        return 2
    path = args.server or args.blueprint
    if not path:
        print("Give a Blueprint file, or --server with a release settings file.", file=sys.stderr)
        return 2
    if not os.path.isfile(path):
        print(f"No such file: {path}", file=sys.stderr)
        return 2
    base = os.environ["MANOR_URL"].rstrip("/")
    key = os.environ["MANOR_ACCESS_KEY"]
    workspace_id = os.environ["MANOR_WORKSPACE_ID"]
    if args.server:
        repo = args.repo or os.environ.get("GITHUB_REPOSITORY") or ""
        sha = args.sha or os.environ.get("GITHUB_SHA") or ""
        if not repo or not sha:
            print("Name the commit: --repo and --sha, or GITHUB_REPOSITORY and GITHUB_SHA.", file=sys.stderr)
            return 2
        try:
            me = call_tool(base, key, "whoami", {})
            if me.get("workspace_id") and me["workspace_id"] != workspace_id:
                print("This access key is limited to a different Workspace than MANOR_WORKSPACE_ID.", file=sys.stderr)
                return 2
            ok, lines = deploy_server(base, key, workspace_id, args.server, repo, sha)
        except Refused as refused:
            ok, lines = False, describe_refusal(refused.detail)
        except SystemExit as stop:
            print(stop, file=sys.stderr)
            return 2
        print("\n".join(lines), file=sys.stdout if ok else sys.stderr)
        _summary(lines, ok=ok)
        return 0 if ok else 1

    try:
        me = call_tool(base, key, "whoami", {})
        if me.get("workspace_id") and me["workspace_id"] != workspace_id:
            print("This access key is limited to a different Workspace than MANOR_WORKSPACE_ID.", file=sys.stderr)
            return 2
        arguments: dict[str, Any] = {"workspace_id": workspace_id, "upload_id": upload(base, key, args.blueprint),
                                     "check_only": args.check, "adopt": args.adopt}
        notes = args.notes or os.environ.get("MANOR_RELEASE_NOTES")
        if notes:
            arguments["release_notes"] = notes[:4000]
        result = call_tool(base, key, "deploy_workspace", arguments)
    except Refused as refused:
        lines = describe_refusal(refused.detail)
        print("Manor did not deploy this file.\n" + "\n".join(lines), file=sys.stderr)
        _summary(lines, ok=False)
        return 1
    except SystemExit as stop:
        print(stop, file=sys.stderr)
        return 2
    lines = describe_success(result)
    print("\n".join(lines))
    _summary(lines, ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
