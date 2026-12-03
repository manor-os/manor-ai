"""A Workflow's declared production: what its runs show as stages and units."""

import pytest

from packages.core.services.workflow_production import (
    normalize_workflow_production,
    workflow_run_production,
)


PRODUCTION = {
    "unit": {"name": "Scenes", "i18n": {"zh": {"name": "镜头"}}},
    "units_from": "script_packet.blocks",
    "final_from": "__result.state.artifact",
    "unit_fields": {"id": "block_id", "title": "prop", "duration": "duration_seconds"},
    "lanes": [{"key": "narration", "label": "Narration", "from": "narration"}],
    "stages": [
        {"label": "Script", "steps": ["write_script"]},
        {"label": "Scenes", "i18n": {"zh": {"label": "镜头制作"}}, "steps": ["make"], "counts_units": True, "weight": 3},
    ],
}
STEPS = [{"id": "start", "type": "trigger", "config": {"run_inputs": [], "production": PRODUCTION}},
         {"id": "write_script", "type": "agent", "config": {}}]


def test_a_run_shows_its_planned_units_with_their_lanes_in_the_viewers_language():
    variables = {"script_packet": {"blocks": [
        {"block_id": "block_001", "prop": "An hourglass", "duration_seconds": 10, "narration": "Time is gone."},
        {"block_id": "block_002", "prop": "A sign", "duration_seconds": "ten", "narration": "Choose again?"},
    ]}}
    view = workflow_run_production(STEPS, variables, locale="zh")
    assert view["media"] == "video"
    assert view["unit"] == {"name": "镜头"}
    assert [stage["label"] for stage in view["stages"]] == ["Script", "镜头制作"]
    assert view["stages"][1] == {"label": "镜头制作", "steps": ["make"], "counts_units": True, "weight": 3}
    assert view["units"] == [
        {"id": "block_001", "title": "An hourglass", "duration_s": 10, "lanes": {"narration": "Time is gone."}},
        # A duration that is not a number is left out rather than guessed.
        {"id": "block_002", "title": "A sign", "duration_s": None, "lanes": {"narration": "Choose again?"}},
    ]
    # Before the plan exists the stages still show, with no units and no finished video yet.
    assert workflow_run_production(STEPS, {}, locale="en")["units"] == []
    assert "final" not in view
    # Once saved, the finished whole is what the view leads with.
    done = workflow_run_production(STEPS, {**variables, "__result": {"state": {"artifact": {
        "document_id": "01DOC", "filename": "stickman-video.mp4", "fs_path": "Workspaces/x/final.mp4"}}}})
    assert done["final"] == {"document_id": "01DOC", "name": "stickman-video.mp4"}
    # A Workflow without production keeps the plain run view.
    assert workflow_run_production([{"id": "start", "type": "trigger", "config": {}}], variables) is None


def test_a_retry_knows_which_units_earlier_attempts_already_made():
    from packages.core.services.workflow_production import production_progress, production_unit_steps

    config = normalize_workflow_production(PRODUCTION)
    assert production_unit_steps(config) == {"make"}
    variables = {"script_packet": {"blocks": [
        {"block_id": "block_001", "prop": "An hourglass"},
        {"block_id": "block_002", "prop": "A sign"},
        {"block_id": "block_003", "prop": "A door"},
    ]}}
    clip = lambda job_id, name, status="completed", at="1", **extra: {  # noqa: E731
        "id": job_id, "status": status, "kind": "video", "output_name": name, "created_at": at,
        "result_url": f"/api/v1/fs/e/{name}", **extra}
    progress = production_progress(config, variables, [
        clip("j1", "stickman-block_001-r1.mp4", at="1"),
        clip("j2", "stickman-block_001-r2.mp4", at="2"),             # the newest finished clip of a unit wins
        clip("j3", "stickman-block_002.mp4", status="failed"),      # a failed take made nothing
        clip("j4", "anything.mp4", unit_id="block_003", kind="image"),  # another kind of media is not a scene
    ])
    assert [(unit["unit_id"], unit["clip"]["job_id"]) for unit in progress["units_made"]] == [("block_001", "j2")]
    assert progress["units_to_make"] == [{"unit_id": "block_002", "title": "A sign"},
                                         {"unit_id": "block_003", "title": "A door"}]
    # A recorded unit id, a whole id in the saved name, or a bare unit number all name the unit; a take number does not.
    from packages.core.services.workflow_production import clip_unit_id
    shots = ["S01", "S05", "S12"]
    assert clip_unit_id({"output_name": "song-S05-take1.mp4"}, shots) == "S05"
    assert clip_unit_id({"output_name": "shot-12.mp4"}, shots) == "S12"
    assert clip_unit_id({"unit_id": "S01", "output_name": "x.mp4"}, shots) == "S01"
    assert clip_unit_id({"output_name": "S015-take1.mp4"}, shots) is None
    # Without a plan there is nothing to count.
    assert production_progress(config, {}, []) is None
    # The retried step is told what is made and what is left, so it pays only for the rest.
    from packages.core.ai.workflow_runner import _workflow_agent_resume_prompt
    prompt = _workflow_agent_resume_prompt(
        {"status": "failed", "resume_strategy": "reexecute", "agent_retry_recovery": True, "production_progress": progress},
        runtime_context={"workflow_run_id": "run2"}, step_id="make",
    )
    assert "make only units_to_make" in prompt and '"block_002"' in prompt and "stickman-block_001-r2.mp4" in prompt


def test_the_step_that_makes_units_knows_how_much_storage_they_need():
    """The storage precheck sizes what is left to make, not what was already made."""
    from packages.core.services.storage_capacity import estimate_media_bytes
    from packages.core.services.workflow_production import production_storage_bytes

    steps = [STEPS[0], {"id": "make", "type": "agent", "config": {}}]
    variables = {"script_packet": {"blocks": [{"block_id": f"S{n:02d}", "duration_seconds": 10} for n in range(1, 41)]}}
    shot = estimate_media_bytes("video", duration_seconds=10)
    assert production_storage_bytes(steps, variables, "make") == 40 * shot
    retry = {"status": "failed", "production_progress": {"units_to_make": [{"unit_id": "S39"}, {"unit_id": "S40"}]}}
    assert production_storage_bytes(steps, variables, "make", retry) == 2 * shot
    # Planning steps make no units, and nothing is sized before the plan exists.
    assert production_storage_bytes(steps, variables, "write_script") == 0
    assert production_storage_bytes(steps, {}, "make") == 0


def test_a_song_made_in_one_go_shows_its_stages_and_the_track():
    """Units are optional: a production of another medium leads with its finished whole."""
    song = [{"id": "start", "type": "trigger", "config": {"production": {
        "media": "audio", "final_from": "song",
        "stages": [{"label": "Compose", "steps": ["compose"], "weight": 3}, {"label": "Listen", "steps": ["listen"]}],
        "revise": {"from_step": "compose", "notes_input": "revision_notes"},
    }}}]
    view = workflow_run_production(song, {"song": {"document_id": "01SONG", "name": "anthem.mp3"}})
    assert (view["media"], view["units"], view["final"]) == ("audio", [], {"document_id": "01SONG", "name": "anthem.mp3"})


@pytest.mark.parametrize("production", [
    {"stages": []},
    {"stages": [{"label": "A", "steps": []}]},
    {"stages": [{"label": "A", "steps": ["a"], "weight": 0}]},
    {"stages": [{"label": "A", "steps": ["a"]}], "units_from": "a..b"},
    {"stages": [{"label": "A", "steps": ["a"]}], "unit_fields": {"id": "bad field"}},
    {"stages": [{"label": "A", "steps": ["a"]}], "lanes": [{"key": "n", "label": "N", "from": "x", "script": 1}]},
    {"stages": [{"label": "A", "steps": ["a"]}], "layout": "timeline"},
    {"stages": [{"label": "A", "steps": ["a"]}], "media": "3d"},
    {"stages": [{"label": "A", "steps": ["a"]}], "revise": {"from_step": "a"}},
    {"stages": [{"label": "A", "steps": ["a"]}], "revise": {"from_step": "a", "notes_input": "bad key"}},
])
def test_production_is_validated(production):
    with pytest.raises(ValueError):
        normalize_workflow_production(production)


@pytest.mark.parametrize("context", [[], {"__receipt": "made"}, {"cache": "__receipt"}, {"notes": "made"}])
def test_revision_context_cannot_replace_runtime_fields_or_the_new_note(context):
    with pytest.raises(ValueError, match="context_inputs"):
        normalize_workflow_production({"stages": [{"label": "Make", "steps": ["make"]}], "revise": {
            "from_step": "make", "notes_input": "notes", "context_inputs": context,
        }})


@pytest.mark.parametrize("media, target, source", [
    ("video", "picture", "clean_cut"), ("image", "approved_brief", "catalog_brief"),
])
def test_revision_carries_only_declared_context_without_mutating_the_finished_run(media, target, source):
    from packages.core.services.workflow_production import production_revision_inputs

    revise = normalize_workflow_production({"media": media, "stages": [{"label": "Make", "steps": ["make"]}],
        "revise": {"from_step": "make", "notes_input": "notes", "context_inputs": {target: source}},
    })["revise"]
    previous = {source: {"document_id": "saved-document"}, "unrequested": "private", "__receipt": "private"}
    patch = production_revision_inputs(revise, previous, notes="Change the colour", unit_versions={})
    assert patch == {target: {"document_id": "saved-document"}, "notes": "Change the colour"}
    patch[target]["document_id"] = "another-document"
    assert previous[source] == {"document_id": "saved-document"}


def test_saving_a_workflow_refuses_an_invalid_production():
    from packages.core.services.workflow_service import validate_workflow_steps

    bad = [{**STEPS[0], "config": {"production": {"stages": []}}}, *STEPS[1:]]
    result = validate_workflow_steps(bad)
    assert any(error.get("code") == "invalid_production" for error in result["errors"]), result
    # A workflow_project node's own `production` ("take") is another setting, not the run's display.
    take = [*STEPS, {"id": "open_take", "type": "workflow_project", "config": {
        "operation": "get", "project_id": "{{episode_id}}", "project_type": "episode", "production": "take"}}]
    assert not any(error.get("code") == "invalid_production"
                   for error in validate_workflow_steps(take)["errors"])




# The Make a Music Video stages and weights; the run page weighs them the same way.
MUSIC_VIDEO = normalize_workflow_production({
    "unit": {"name": "Shots"}, "units_from": "storyboard.shots", "unit_fields": {"id": "shot_id"},
    "stages": [
        {"label": "Storyboard", "steps": ["scope_song", "create_storyboard"], "weight": 1.5},
        {"label": "Your approval", "steps": ["review_storyboard"], "weight": 0.5},
        {"label": "Shots", "steps": ["produce"], "counts_units": True, "weight": 5},
        {"label": "Lyrics and mix", "steps": ["compose"], "weight": 1},
        {"label": "Check", "steps": ["quality_check"], "weight": 0.5},
        {"label": "Your review", "steps": ["watch"], "weight": 0.5},
        {"label": "Ready", "steps": ["done"], "weight": 0.25},
    ],
})


def test_a_run_counts_the_same_percent_as_its_run_page():
    # Prod 2026-11-13: the card counted every step alike and read 18% while the run page read 6%.
    from packages.core.services.workflow_production import production_percent, production_units_share

    steps = [{"id": "scope_song", "status": "completed"}, {"id": "create_storyboard", "status": "running"},
             {"id": "produce", "status": "pending"}]
    assert production_percent(MUSIC_VIDEO, steps, "create_storyboard", "running", None) == 6
    # Making shots: 2 of 4 made, one generating (0.5), one queued.
    variables = {"storyboard": {"shots": [{"shot_id": f"S0{n}"} for n in range(1, 5)]}}
    jobs = [{"id": "a", "status": "completed", "kind": "video", "unit_id": "S01", "created_at": "1"},
            {"id": "b", "status": "completed", "kind": "video", "unit_id": "S02", "created_at": "2"},
            {"id": "c", "status": "processing", "kind": "video", "unit_id": "S03", "phase": "generating", "created_at": "3"},
            {"id": "d", "status": "pending", "kind": "video", "unit_id": "S04", "created_at": "4"}]
    share = production_units_share(MUSIC_VIDEO, variables, jobs, set())
    assert share == 2.5 / 4
    shots = [{"id": "scope_song", "status": "completed"}, {"id": "create_storyboard", "status": "completed"},
             {"id": "review_storyboard", "status": "completed"}, {"id": "produce", "status": "running"}]
    # (1.5 + 0.5 + 5 * 0.625) / 9.25
    assert production_percent(MUSIC_VIDEO, shots, "produce", "running", share) == 55
    # A shot remade after it was made counts as being made again; a failed request without a clip is no part.
    remade = jobs[:1] + [{"id": "a2", "status": "processing", "kind": "video", "lineage_root": "a", "unit_id": "S01",
                          "phase": "saving", "created_at": "5"}]
    assert production_units_share(MUSIC_VIDEO, variables, remade, {"S02"}) == (0.9 + 1) / 4
    unplanned = [{"id": "x", "status": "failed", "kind": "video", "output_name": "videos/s1.mp4", "created_at": "1"},
                 {"id": "y", "status": "completed", "kind": "video", "output_name": "videos/s1.mp4", "created_at": "2"},
                 {"id": "z", "status": "completed", "kind": "video", "output_name": "videos/s1-r01.mp4", "created_at": "3"}]
    assert production_units_share(MUSIC_VIDEO, {}, unplanned, set()) == 1.0
    assert production_units_share(MUSIC_VIDEO, {}, unplanned[:1], set()) is None


def test_a_later_stage_step_that_ran_early_does_not_skip_the_stages_before_it():
    # Prod 2026-11-13: lyrics written before the storyboard review marked Shots done: 7/7 "Ready" and 72%,
    # then 22% once the storyboard was approved.
    from copy import deepcopy

    from packages.core.services.workflow_production import production_percent, production_stage_states

    config = deepcopy(MUSIC_VIDEO)
    config["stages"][3]["steps"] = ["write_lyrics", "compose"]
    steps = [{"id": "scope_song", "status": "completed"}, {"id": "create_storyboard", "status": "completed"},
             {"id": "write_lyrics", "status": "completed"}, {"id": "review_storyboard", "status": "paused"},
             {"id": "produce", "status": "pending"}, {"id": "compose", "status": "pending"}]
    states = production_stage_states(config, steps, "review_storyboard", "paused")
    assert states[:4] == ["done", "active", "pending", "pending"]
    # Storyboard (1.5) over 9.25: Shots no longer counts as made.
    assert production_percent(config, steps, "review_storyboard", "paused", 0.0) == 16
    # A stage the run went around is still behind it once the run works in a later one.
    later = [*steps[:2], {"id": "review_storyboard", "status": "completed"}, {"id": "quality_check", "status": "running"}]
    assert production_stage_states(MUSIC_VIDEO, later, "quality_check", "running")[:5] == [
        "done", "done", "done", "done", "active"]
    # Local 2026-11-13: after a final-review change the trace still showed the storyboard review
    # "paused" from the first round, so "Your approval" read active at 71% while the check ran.
    stale = [*later[:2], {"id": "review_storyboard", "status": "paused"}, later[3]]
    assert production_stage_states(MUSIC_VIDEO, stale, "quality_check", "running")[:5] == [
        "done", "done", "done", "done", "active"]


def test_a_run_shows_the_stages_it_froze_not_a_later_definition():
    from types import SimpleNamespace

    from packages.core.services.workflow_production import run_production_steps

    later = [{**STEPS[0], "config": {**STEPS[0]["config"], "production": {
        **PRODUCTION, "stages": [{"label": "Your change", "steps": ["gate"]}, *PRODUCTION["stages"]]}}}, *STEPS[1:]]
    frozen = SimpleNamespace(execution_snapshot={"steps": STEPS})
    labels = [stage["label"] for stage in workflow_run_production(run_production_steps(frozen, later), {})["stages"]]
    assert labels == ["Script", "Scenes"]
    # A run with no snapshot shows the current definition.
    legacy = SimpleNamespace(execution_snapshot=None)
    assert workflow_run_production(run_production_steps(legacy, later), {})["stages"][0]["label"] == "Your change"


def test_a_stage_a_revision_keeps_counts_as_done_from_its_start():
    # Local 2026-11-13: a note about subtitle placement restarted the bar at 6% "Storyboard",
    # though only the lyrics and the mix were made again.
    from packages.core.services.workflow_production import (
        production_percent, production_reused_stages, production_stage_states,
    )

    # A second, unrelated production: a podcast whose script a voice-only change keeps.
    podcast = normalize_workflow_production({"stages": [
        {"label": "Script", "steps": ["plan", "write_script"], "reused_when": "change.script == false", "weight": 2},
        {"label": "Voices", "steps": ["record"], "weight": 2},
    ]})
    steps = [{"id": "plan", "status": "running"}, {"id": "write_script", "status": "pending"}, {"id": "record", "status": "pending"}]
    kept = production_reused_stages(podcast, {"change": {"script": False}})
    assert [stage.get("reused", False) for stage in kept["stages"]] == [True, False]
    # The routing step running again inside the kept stage does not make it active; the next stage is to do.
    assert production_stage_states(kept, steps, "plan", "running") == ["done", "pending"]
    assert production_percent(kept, steps, "plan", "running", None) == 50
    fresh = production_reused_stages(podcast, {"change": {"script": True}})
    assert production_stage_states(fresh, steps, "plan", "running") == ["active", "pending"]
    # A first run has no change: nothing is reused, and an unreadable expression reuses nothing.
    assert not any(stage.get("reused") for stage in production_reused_stages(podcast, {})["stages"])
    with pytest.raises(ValueError):
        normalize_workflow_production({"stages": [{"label": "Script", "steps": ["plan"], "reused_when": ""}]})
