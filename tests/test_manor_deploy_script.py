"""The CI deploy script the Manor plugin ships: exit status and what it tells the person reading the CI log."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
import yaml

CI = Path(__file__).resolve().parents[1] / "plugins" / "manor" / "ci"


def _script():
    spec = importlib.util.spec_from_file_location("manor_deploy", CI / "manor_deploy.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def deploy(tmp_path, monkeypatch):
    module = _script()
    blueprint = tmp_path / "blueprint.json"
    blueprint.write_text("{}")
    summary = tmp_path / "summary.md"
    for name, value in {"MANOR_URL": "https://manor.test/", "MANOR_ACCESS_KEY": "manor_pat_secret",
                        "MANOR_WORKSPACE_ID": "ws-1", "GITHUB_STEP_SUMMARY": str(summary)}.items():
        monkeypatch.setenv(name, value)
    calls = []

    def run(answer, *flags, key_workspace="ws-1"):
        def call_tool(base, key, name, arguments):
            calls.append((base, name, arguments))
            if name == "whoami":
                return {"workspace_id": key_workspace}
            if isinstance(answer, module.Refused):
                raise answer
            return answer

        monkeypatch.setattr(module, "call_tool", call_tool)
        monkeypatch.setattr(module, "upload", lambda base, key, path: "upload-1")
        return module.main([str(blueprint), *flags])

    return module, run, calls, summary


def test_a_deploy_reports_what_changed_and_a_check_sends_check_only(deploy, capsys):
    module, run, calls, summary = deploy
    assert run({"deployed": True, "release": {"version": "1.2.0"},
                "applied": {"updated": [{"key": "service_code"}], "kept_yours": ["workflow:intake"]}}) == 0
    out = capsys.readouterr().out
    assert "Deployed release 1.2.0." in out and "service_code" in out and "workflow:intake" in out
    assert calls[-1] == ("https://manor.test", "deploy_workspace",
                         {"workspace_id": "ws-1", "upload_id": "upload-1", "check_only": False, "adopt": False})

    assert run({"deployed": False, "check_only": True, "release": {"version": "1.2.1", "would_publish": True},
                "rehearsal": {"passed": True, "summary": "Rehearsal passed: 5 steps on a copy with data."}},
               "--check", "--adopt", "--notes", "from main") == 0
    assert calls[-1][2] == {"workspace_id": "ws-1", "upload_id": "upload-1", "check_only": True, "adopt": True,
                            "release_notes": "from main"}
    assert "Check passed. This file would be release 1.2.1." in capsys.readouterr().out
    assert summary.read_text().count("Manor deploy ✅") == 2


def test_a_refusal_fails_the_job_and_names_the_stage_and_the_failed_step(deploy, capsys):
    module, run, _, summary = deploy
    refused = module.Refused({
        "deployed": False, "stage": "apply", "status": 422, "release": {"version": "1.2.0"},
        "error": {"code": "rehearsal_failed", "message": "The update was not applied.",
                  "rehearsal": {"steps": [{"name": "copy", "ok": True},
                                          {"name": "scenario: stock", "ok": False, "detail": "status 500, expected 200"}]}},
    })
    assert run(refused) == 1
    err = capsys.readouterr().err
    assert "Stopped at: apply" in err
    assert "Failed step on the copy of the data: scenario: stock: status 500, expected 200" in err
    assert "Release 1.2.0 is published" in err
    assert "manor_pat_secret" not in err and "Manor deploy ❌" in summary.read_text()


def test_a_key_for_another_workspace_or_missing_settings_stop_before_anything_is_sent(deploy, monkeypatch, capsys):
    module, run, calls, _ = deploy
    assert run({}, key_workspace="ws-2") == 2
    assert [name for _, name, _ in calls] == ["whoami"]
    assert "different Workspace" in capsys.readouterr().err

    monkeypatch.delenv("MANOR_ACCESS_KEY")
    assert run({}) == 2
    assert "Set MANOR_ACCESS_KEY." in capsys.readouterr().err


def test_the_workflow_checks_pull_requests_deploys_main_and_keeps_the_key_secret():
    workflow = yaml.safe_load((CI / "manor-deploy.workflow.yml").read_text())
    triggers = workflow[True] if True in workflow else workflow["on"]  # YAML 1.1 reads `on` as True
    assert set(triggers) == {"push", "pull_request"} and triggers["push"]["branches"] == ["main"]
    step = workflow["jobs"]["deploy"]["steps"][-1]
    assert step["env"]["MANOR_ACCESS_KEY"] == "${{ secrets.MANOR_ACCESS_KEY }}"
    # Commit text reaches the script through the environment, never pasted into the shell line.
    assert "head_commit" not in step["run"] and "--adopt $CHECK" in step["run"]


def test_a_server_deploy_builds_the_commit_releases_it_and_says_why_when_it_did_not(tmp_path, monkeypatch, capsys):
    module = _script()
    settings = tmp_path / "manor-server.json"
    settings.write_text('{"port": 3000, "health_path": "/health"}')
    for name, value in {"MANOR_URL": "https://manor.test", "MANOR_ACCESS_KEY": "manor_pat_secret",
                        "MANOR_WORKSPACE_ID": "ws-1", "GITHUB_REPOSITORY": "acme/app", "GITHUB_SHA": "a" * 40,
                        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md")}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(module.time if hasattr(module, "time") else __import__("time"), "sleep", lambda s: None)
    calls, answers = [], []

    def call_tool(base, key, name, arguments):
        calls.append((name, arguments))
        if name == "whoami":
            return {"workspace_id": "ws-1"}
        if name == "build_workspace_server":
            return {"build_id": "b1", "status": "queued"}
        return answers.pop(0)

    monkeypatch.setattr(module, "call_tool", call_tool)
    answers[:] = [{"status": "building"}, {"status": "succeeded", "release_plan": {"auto": True}},
                  {"status": "succeeded", "release_plan": {"auto": True, "outcome": {"released": 4}}}]
    assert module.main(["--server", str(settings)]) == 0
    build = next(arguments for name, arguments in calls if name == "build_workspace_server")
    assert build["source"] == {"kind": "github", "repo": "acme/app", "ref": "a" * 40}
    assert build["release"] == {"port": 3000, "health_path": "/health"}
    assert "server version 4" in capsys.readouterr().out
    answers[:] = [{"status": "succeeded", "release_plan": {"outcome": {
        "error": "rehearsal_failed", "message": "Not released. Rehearsal failed at server starts"}}}]
    assert module.main(["--server", str(settings)]) == 1
    err = capsys.readouterr().err
    assert "Rehearsal failed at server starts" in err and "keeps serving" in err and "manor_pat_secret" not in err
    answers[:] = [{"status": "failed", "error": "The build failed", "refused": [{"host": "example.com"}]}]
    assert module.main(["--server", str(settings)]) == 1
    assert "example.com" in capsys.readouterr().err
    monkeypatch.delenv("GITHUB_SHA")
    assert module.main(["--server", str(settings)]) == 2


def test_the_server_workflow_deploys_every_push_to_main_and_keeps_the_key_secret():
    workflow = yaml.safe_load((CI / "manor-server.workflow.yml").read_text())
    triggers = workflow[True] if True in workflow else workflow["on"]
    assert set(triggers) == {"push"} and triggers["push"]["branches"] == ["main"]
    step = workflow["jobs"]["deploy"]["steps"][-1]
    assert step["env"]["MANOR_ACCESS_KEY"] == "${{ secrets.MANOR_ACCESS_KEY }}"
    assert step["run"] == "python3 manor/manor_deploy.py --server manor/manor-server.json"
