"""Workspace Architect turns that run without a request holding them: the
build of a confirmed plan, and turns whose process died mid-turn."""
from __future__ import annotations

import logging

from packages.core.celery_app import celery_app
from packages.core.database import async_session
from packages.core.queues import CeleryQueue
from packages.core.services import workspace_draft_service as draft_service
from packages.core.tasks._runtime import run_in_worker

logger = logging.getLogger(__name__)


def enqueue_draft_turn_recovery(draft_id: str) -> bool:
    """Best-effort broker handoff; the draft's turn request stays the durable source."""
    try:
        resume_draft_turn_task.apply_async(args=(draft_id,), queue=CeleryQueue.INTERACTIVE.value)
        return True
    except Exception:
        logger.exception("Could not enqueue Architect turn recovery for draft %s; the sweep will retry", draft_id)
        return False


async def resume_draft_turn(draft_id: str) -> bool:
    async with async_session() as db:
        was_build = await draft_service.build_turn_requested(db, draft_id=draft_id)
        resumed = await draft_service.resume_requested_turn(db, draft_id=draft_id)
        await db.commit()
    # A confirmed plan that is now built becomes its Workspace without another
    # click; one that is not built yet is built on, without the person.
    if await create_confirmed_workspace(draft_id) is None:
        if await continue_confirmed_build(draft_id) is None and resumed and was_build:
            await _tell_creator_the_build_waits(draft_id)
    return resumed


def _draft_locale(draft, user) -> str | None:
    from packages.core.i18n import text_locale

    asked = next((str(message.get("content") or "") for message in reversed(draft.messages or [])
                  if message.get("role") == "user"), "") or str((draft.fields or {}).get("initial_brief") or "")
    # The language they wrote the brief in says more than an account default.
    return text_locale(asked) or getattr(user, "locale", None)


async def _creator_notice(draft_id: str, copy: str) -> tuple[str, str, str, str] | None:
    """(entity, creator, title, body) of a notice about this draft, in the creator's language."""
    from packages.core.i18n import t
    from packages.core.models.user import User

    async with async_session() as db:
        draft = await db.get(draft_service.WorkspaceDraft, draft_id)
        if draft is None or not draft.user_id:
            return None
        locale = _draft_locale(draft, await db.get(User, draft.user_id))
        name = str((draft.fields or {}).get("name") or "").strip() or "Workspace"
        return (draft.entity_id, draft.user_id, t(f"workspace_draft.{copy}.title", locale=locale, name=name),
                t(f"workspace_draft.{copy}.body", locale=locale))


async def _tell_creator_it_is_created(draft_id: str, workspace_id: str) -> None:
    from packages.core.services.notify import notify

    try:
        notice = await _creator_notice(draft_id, "created")
        if notice is not None:
            entity_id, user_id, title, body = notice
            await notify(entity_id, user_id, "workspace_created", title, body=body,
                         link=f"/workspaces/{workspace_id}", workspace_id=workspace_id,
                         idempotency_key=f"workspace-draft:{draft_id}:created")
    except Exception:  # noqa: BLE001 - telling them never undoes what was built
        logger.exception("Could not tell the creator that draft %s became a Workspace", draft_id)


async def _tell_creator_the_page_changed(draft_id: str) -> None:
    """The build had to change the page they approved: it waits for their OK."""
    from packages.core.services.notify import notify

    from packages.core.services.workspace_page_draft import page_versions

    try:
        async with async_session() as db:
            draft = await db.get(draft_service.WorkspaceDraft, draft_id)
            versions = page_versions(dict(draft.fields or {})) if draft is not None else []
        notice = await _creator_notice(draft_id, "page_changed")
        if notice is not None:
            entity_id, user_id, title, body = notice
            await notify(entity_id, user_id, "workspace_build_needs_you", title, body=body,
                         link=f"/workspaces/new?draft={draft_id}",
                         idempotency_key=f"workspace-draft:{draft_id}:page-changed:{len(versions)}")
    except Exception:  # noqa: BLE001 - the draft itself shows what changed
        logger.exception("Could not tell the creator that the page of draft %s changed", draft_id)


async def _tell_creator_the_build_waits(draft_id: str) -> None:
    """Nobody watches a background build: say when it waits on its creator."""
    from packages.core.services.notify import notify

    try:
        async with async_session() as db:
            draft = await db.get(draft_service.WorkspaceDraft, draft_id)
            waits_on = None if draft is None else draft_service.build_waits_on_person(draft)
            turns = len(draft.messages or []) if draft is not None else 0
        notice = None if waits_on is None else await _creator_notice(
            draft_id, "question" if waits_on == "question" else "plan_changed")
        if notice is not None:
            entity_id, user_id, title, body = notice
            await notify(entity_id, user_id, "workspace_build_needs_you", title, body=body,
                         link=f"/workspaces/new?draft={draft_id}",
                         idempotency_key=f"workspace-draft:{draft_id}:needs-you:{turns}")
    except Exception:  # noqa: BLE001 - the draft itself still shows what it waits for
        logger.exception("Could not tell the creator that draft %s waits on them", draft_id)


async def continue_confirmed_build(draft_id: str) -> str | None:
    """Hand a confirmed plan's next build turn to a worker, or tell the
    operators once it is out of attempts."""
    from packages.core.services.platform_faults import report_platform_fault

    async with async_session() as db:
        outcome = await draft_service.continue_confirmed_build(db, draft_id=draft_id)
        if outcome is None:
            await db.rollback()
            return None
        draft = await db.get(draft_service.WorkspaceDraft, draft_id)
        context = {"entity_id": draft.entity_id, "user_id": draft.user_id, "missing": list(draft.missing or []),
                   "attempts": draft_service.BUILD_TURN_ATTEMPTS}
        await db.commit()
    if outcome == draft_service.BUILD_CONTINUED:
        enqueue_draft_turn_recovery(draft_id)
    else:
        await report_platform_fault(
            target=f"workspace_draft:{draft_id}", code="workspace_build_stalled",
            summary="A confirmed Workspace plan was not built after its build turns; its creator is waiting.",
            context=context,
        )
    return outcome


async def _page_failures(db, *, workspace_id: str, user_id: str) -> list[str]:
    """What the new Workspace's App page fails on when it is read as its creator, with records in it.

    Runs inside the transaction that creates the Workspace, so a page that
    fails is never seen. A draft has no Workspace to read, which makes this
    the first time its page meets data (sample records where it has none).
    The check failing to run says nothing about the page.
    """
    from packages.core.models.workspace import Workspace
    from packages.core.services.workspace_app_selfcheck import self_check_app_page, self_check_user

    try:
        async with db.begin_nested():
            workspace = await db.get(Workspace, workspace_id)
            user = await self_check_user(db, workspace, user_id) if workspace is not None else None
            if user is None:
                logger.warning("The App page of new Workspace %s was not read: its creator cannot manage it", workspace_id)
                return []
            report = await self_check_app_page(db, workspace, user=user)
    except Exception:  # noqa: BLE001 - a platform fault must not stop a creation
        logger.warning("Could not read the App page of new Workspace %s", workspace_id, exc_info=True)
        return []
    logger.info("App page of new Workspace %s read before it is created (samples: %s): %s",
                workspace_id, ", ".join(report.get("sampled") or []) or "none", report["summary"])
    return list(report["read_failures"])


async def _flow_failures(db, *, workspace_id: str, entity_id: str, user_id: str) -> list[dict[str, str]]:
    """What the new Workspace's Workflows fail on when each is rehearsed as its creator.

    Runs inside the transaction that creates the Workspace and keeps nothing:
    every step that only works on Manor's own records runs for real on sample
    form values, every other step is stood in for. Only a step that ran for
    real counts as a failure. Raises when the rehearsal itself broke.
    """
    from packages.core.services.workflow_rehearsal import FAILED, rehearse_workspace_workflows

    results = await rehearse_workspace_workflows(db, workspace_id=workspace_id, entity_id=entity_id, user_id=user_id)
    logger.info("Workflows of new Workspace %s rehearsed before it is created: %s", workspace_id, _described(results))
    return await _findings(db, [result for result in results if result.outcome == FAILED])


async def _findings(db, failed: list) -> list[dict[str, str]]:
    """What each failed Workflow's designer is told, under the key the draft knows it by."""
    if not failed:
        return []
    from sqlalchemy import select

    from packages.core.models.workflow import WorkflowTemplateInstallation

    # The draft knows each Workflow by the key it was installed under.
    keys = dict((await db.execute(select(
        WorkflowTemplateInstallation.workflow_id, WorkflowTemplateInstallation.component_key,
    ).where(WorkflowTemplateInstallation.workflow_id.in_([result.workflow_id for result in failed])))).all())
    return [{"workflow": result.name, "slug": str(keys.get(result.workflow_id) or ""), "message": result.finding()}
            for result in failed]


# ── The trial: the built Workflows run with their real Agents, in a copy nobody sees ──

def _described(results: list) -> str:
    from packages.core.services.workflow_rehearsal import PASSED

    return "; ".join(
        f"{result.name}: {result.outcome}" + (
            "" if result.outcome == PASSED else f" at {result.step!r} ({result.reason})" if result.step
            else f" ({result.reason})")
        for result in results) or "none"


async def _end_trial(draft_id: str, workspace_id: str, entity_id: str, *, findings: list[dict[str, str]],
                     broke: str = "") -> str:
    """Remove a trial's copy and record how the trial ended on its draft."""
    from packages.core.services.platform_faults import report_platform_fault
    from packages.core.services.workspace_rehearsal_copy import remove_rehearsal_copy

    try:
        async with async_session() as db:
            await remove_rehearsal_copy(db, workspace_id=workspace_id, entity_id=entity_id)
            await db.commit()
    except Exception:  # noqa: BLE001 - it stays out of every list; the sweep removes it
        logger.exception("Could not remove trial copy %s of draft %s", workspace_id, draft_id)
    async with async_session() as db:
        outcome = await draft_service.end_trial(db, draft_id=draft_id, findings=findings, broke=broke)
        await db.commit()
    logger.info("Draft %s: the trial of its Workflows ended %s", draft_id, outcome)
    if outcome in {"failed", "skipped"}:
        try:
            await report_platform_fault(
                target=f"workspace_draft:{draft_id}",
                code="workspace_flows_unproven" if outcome == "failed" else "workspace_flow_trial_broke",
                summary=("A Workspace is created with a Workflow that still fails its trial after going back once."
                         if outcome == "failed" else
                         "The trial of a built draft's Workflows broke; its Workspace is created without one."),
                context={"entity_id": entity_id, "draft_id": draft_id, "error": broke[:400],
                         "failures": [row["message"] for row in findings][:8]},
            )
        except Exception:  # noqa: BLE001 - the creation goes on either way
            logger.exception("Could not report the trial of draft %s", draft_id)
    return outcome


async def try_built_workflows(draft_id: str) -> str | None:
    """Try a built draft's Workflows in its trial copy, remove the copy, and go on to create the Workspace."""
    from packages.core.services.workflow_rehearsal import FAILED, trial_workspace_workflows

    async with async_session() as db:
        draft = await db.get(draft_service.WorkspaceDraft, draft_id)
        fields = dict(draft.fields or {}) if draft is not None else {}
        trial = (fields.get(draft_service.FLOW_PROOF_FIELD) or {}).get("trial") or {}
        if draft is None or trial.get("state") != "running" or not trial.get("workspace_id"):
            return None
        workspace_id, entity_id, user_id = str(trial["workspace_id"]), draft.entity_id, draft.user_id
        about = " ".join(str(fields.get(key) or "").strip() for key in ("name", "operating_context", "primary_work"))
    findings: list[dict[str, str]] = []
    broke = ""
    try:
        results = await trial_workspace_workflows(
            workspace_id=workspace_id, entity_id=entity_id, user_id=user_id, about=about.strip())
        logger.info("Workflows of draft %s tried in copy %s: %s", draft_id, workspace_id, _described(results))
        failed = [result for result in results if result.outcome == FAILED]
        if failed:
            async with async_session() as db:
                findings = await _findings(db, failed)
    except Exception as exc:  # noqa: BLE001 - a trial that cannot run says nothing about the Workflows
        logger.warning("The trial of draft %s in copy %s broke", draft_id, workspace_id, exc_info=True)
        broke = repr(exc)[:400]
    await _end_trial(draft_id, workspace_id, entity_id, findings=findings, broke=broke)
    workspace_id = await create_confirmed_workspace(draft_id)
    if workspace_id is None:
        # Sent back over what the trial found: the build goes on now, as after any build turn.
        await continue_confirmed_build(draft_id)
    return workspace_id


def _enqueue_trial(draft_id: str) -> bool:
    try:
        try_built_workflows_task.apply_async(args=(draft_id,), queue=CeleryQueue.INTERACTIVE.value)
        return True
    except Exception:
        logger.exception("Could not enqueue the trial of draft %s", draft_id)
        return False


async def _trial_under_way(draft_id: str) -> bool:
    """Whether a worker is trying this draft's Workflows now. A trial left running by a lost worker is
    ended here as broken, so the draft goes on to its Workspace."""
    async with async_session() as db:
        draft = await db.get(draft_service.WorkspaceDraft, draft_id)
        fields = dict(draft.fields or {}) if draft is not None else {}
        trial = (fields.get(draft_service.FLOW_PROOF_FIELD) or {}).get("trial") or {}
        if draft is None or trial.get("state") != "running":
            return False
        if draft_service.trial_running(fields):
            return True
        workspace_id, entity_id = str(trial.get("workspace_id") or ""), draft.entity_id
    logger.warning("Draft %s: its trial in copy %s never ended", draft_id, workspace_id)
    await _end_trial(draft_id, workspace_id, entity_id, findings=[], broke="the trial did not end")
    return False


async def _report_unproven(draft_id: str, workspace_id: str, entity_id: str, user_id: str, *, code: str,
                           summary: str, failures: list[str]) -> None:
    from packages.core.services.platform_faults import report_platform_fault

    try:
        await report_platform_fault(
            target=f"workspace:{workspace_id}", code=code, summary=summary,
            context={"entity_id": entity_id, "user_id": user_id, "draft_id": draft_id, "failures": failures[:8]},
        )
    except Exception:  # noqa: BLE001 - the Workspace exists either way
        logger.exception("Could not report %s for Workspace %s", code, workspace_id)


class _RehearsalBroke(RuntimeError):
    """The Workflow rehearsal broke inside the creation; that creation is rolled back and tried without it."""


async def create_confirmed_workspace(draft_id: str) -> str | None:
    """Create the Workspace of a draft whose confirmed plan is built, and start it."""
    from packages.core.services.platform_faults import report_platform_fault

    try:
        return await _create_confirmed_workspace(draft_id)
    except _RehearsalBroke as broke:
        # A rehearsal that cannot run says nothing about the Workflows, and must never cost the person their Workspace.
        async with async_session() as db:
            await draft_service.skip_flow_rehearsal(db, draft_id=draft_id, reason=str(broke))
            await db.commit()
        try:
            await report_platform_fault(
                target=f"workspace_draft:{draft_id}", code="workspace_flow_rehearsal_broke",
                summary="The Workflow rehearsal broke while a Workspace was being created; it was created without one.",
                context={"draft_id": draft_id, "error": str(broke)[:400]},
            )
        except Exception:  # noqa: BLE001
            logger.exception("Could not report the broken rehearsal of draft %s", draft_id)
        return await _create_confirmed_workspace(draft_id)


async def _create_confirmed_workspace(draft_id: str) -> str | None:
    from packages.core.services.workspace_setup_service import (
        dispatch_workspace_post_commit,
        record_workspace_post_commit_dispatch_failure,
    )

    if await _trial_under_way(draft_id):
        return None
    async with async_session() as db:
        # The page the person approved is the page they get; one the build had to change goes back to them.
        changes = await draft_service.return_changed_page(db, draft_id=draft_id)
        await db.commit()
    if changes:
        logger.info("Draft %s: its page changed since it was approved and went back to its creator: %s",
                    draft_id, changes)
        await _tell_creator_the_page_changed(draft_id)
        return None
    async with async_session() as db:
        planned = await db.get(draft_service.WorkspaceDraft, draft_id)
        # Decided before anything is made: what is created for a trial is made as a copy, not as a release.
        tries = planned is not None and draft_service.trial_needed(dict(planned.fields or {}))
        try:
            workspace_id = await draft_service.finalize_confirmed_draft(db, draft_id=draft_id, own_package=not tries)
        except Exception:
            # The draft stays built and confirmed; the sweep tries again.
            await db.rollback()
            logger.exception("Could not create the Workspace of built draft %s", draft_id)
            return None
        if workspace_id is None:
            await db.rollback()
            return None
        draft = await db.get(draft_service.WorkspaceDraft, draft_id)
        entity_id, user_id, fields = draft.entity_id, draft.user_id, dict(draft.fields or {})
        # Read and rehearsed before anyone sees it: a page that fails with records in it goes back to its
        # designer once, and so do Workflows whose own steps fail on sample values.
        failures = await _page_failures(db, workspace_id=workspace_id, user_id=user_id)
        flow_failures: list[dict[str, str]] = []
        if not draft_service.flow_rehearsal_skipped(fields):
            try:
                flow_failures = await _flow_failures(db, workspace_id=workspace_id, entity_id=entity_id, user_id=user_id)
            except Exception as exc:  # noqa: BLE001 - the transaction can no longer be trusted
                logger.warning("The Workflow rehearsal of new Workspace %s broke", workspace_id, exc_info=True)
                try:
                    await db.rollback()
                except Exception:  # noqa: BLE001
                    logger.warning("Could not roll back the creation of Workspace %s", workspace_id, exc_info=True)
                raise _RehearsalBroke(str(exc)) from exc
        page_back = bool(failures) and draft_service.page_can_go_back(fields)
        flows_back = bool(flow_failures) and draft_service.flows_can_go_back(fields)
        if page_back or flows_back:
            await db.rollback()
            returned = []
            if page_back and await draft_service.return_page_to_designer(db, draft_id=draft_id, findings=failures):
                returned.extend(failures)
            if flows_back and await draft_service.return_flows_to_build(
                    db, draft_id=draft_id, findings=flow_failures):
                returned.extend(row["message"] for row in flow_failures)
            if returned:
                await db.commit()
                logger.info("Draft %s: the Workspace built from it failed its checks and went back: %s",
                            draft_id, returned)
            else:
                await db.rollback()
            # Not created: the confirmed build goes on from here.
            return None
        if tries:
            # What a model returns shows only in a real run. The Workspace just made becomes a copy nobody
            # sees, its Workflows are tried there with their real Agents, and the draft stays a draft.
            from packages.core.services.workspace_rehearsal_copy import turn_into_rehearsal_copy

            await turn_into_rehearsal_copy(db, workspace_id=workspace_id, entity_id=entity_id, draft_id=draft_id)
            draft = await db.get(draft_service.WorkspaceDraft, draft_id, populate_existing=True)
            await draft_service.begin_trial(db, draft=draft, workspace_id=workspace_id)
            await db.commit()
            logger.info("Draft %s: its Workflows are tried in copy %s before it is created", draft_id, workspace_id)
            if not _enqueue_trial(draft_id):
                await _end_trial(draft_id, workspace_id, entity_id, findings=[], broke="the trial could not be queued")
                return await _create_confirmed_workspace(draft_id)
            return None
        await db.commit()
        if failures:
            await _report_unproven(
                draft_id, workspace_id, entity_id, user_id, code="workspace_page_unproven", failures=failures,
                summary="A Workspace was created with an App page that still fails its reads after one redesign.")
        if flow_failures:
            await _report_unproven(
                draft_id, workspace_id, entity_id, user_id, code="workspace_flows_unproven",
                failures=[row["message"] for row in flow_failures],
                summary="A Workspace was created with a Workflow that still fails its rehearsal after going back once.")
        try:
            await dispatch_workspace_post_commit(db, workspace_id=workspace_id, entity_id=entity_id)
            await db.commit()
        except Exception as exc:  # noqa: BLE001 - the Workspace exists; its start is retried by its own recovery
            await db.rollback()
            logger.exception("workspace %s was created but startup dispatch failed", workspace_id)
            try:
                await record_workspace_post_commit_dispatch_failure(
                    db, workspace_id=workspace_id, entity_id=entity_id, error=exc)
                await db.commit()
            except Exception:  # noqa: BLE001
                await db.rollback()
                logger.exception("could not record startup dispatch failure for %s", workspace_id)
    await _tell_creator_it_is_created(draft_id, workspace_id)
    return workspace_id


@celery_app.task(
    name="workspace_draft.resume_turn",
    ignore_result=True,
    # An Architect turn runs for minutes; one that overruns is cancelled and
    # counted against the draft's recovery attempts.
    soft_time_limit=1800,
    time_limit=1860,
)
def resume_draft_turn_task(draft_id: str) -> None:
    # The turn claims the draft before any model work, so a duplicate
    # delivery finds it busy (or already answered) and does nothing.
    run_in_worker(resume_draft_turn(draft_id))


@celery_app.task(
    name="workspace_draft.try_workflows",
    ignore_result=True,
    # Model steps of every Workflow, side by side, twice at most; a trial that overruns is ended as broken
    # by the sweep and its Workspace is created without one.
    soft_time_limit=1320,
    time_limit=1380,
)
def try_built_workflows_task(draft_id: str) -> None:
    run_in_worker(try_built_workflows(draft_id))


async def _remove_stale_copies() -> None:
    """Trial copies whose trial must have ended long ago (their removal failed, or their draft is gone)."""
    from packages.core.services.workspace_rehearsal_copy import remove_rehearsal_copy, stale_rehearsal_copies

    async with async_session() as db:
        stale = await stale_rehearsal_copies(db, older_than_seconds=2 * draft_service.TRIAL_STALE_SECONDS)
    for workspace_id, entity_id in stale:
        try:
            async with async_session() as db:
                await remove_rehearsal_copy(db, workspace_id=workspace_id, entity_id=entity_id)
                await db.commit()
        except Exception:  # noqa: BLE001 - tried again on the next sweep
            logger.exception("Could not remove stale trial copy %s", workspace_id)


async def recover_draft_turns(*, now: float | None = None) -> int:
    await _remove_stale_copies()
    async with async_session() as db:
        draft_ids = await draft_service.hand_off_interrupted_turns(db, now=now)
        built = await draft_service.built_confirmed_drafts(db)
        unbuilt = await draft_service.unbuilt_confirmed_drafts(db)
        await db.commit()
    for draft_id in draft_ids:
        enqueue_draft_turn_recovery(draft_id)
    # Built by a turn that ended elsewhere (a message of the person's, a lost worker).
    for draft_id in built:
        await create_confirmed_workspace(draft_id)
    # Left unbuilt by one (a turn past its recoveries, a request too old to run again).
    for draft_id in unbuilt:
        await continue_confirmed_build(draft_id)
    return len(draft_ids)


@celery_app.task(name="workspace_draft.recover_turns", ignore_result=True)
def recover_draft_turns_task() -> None:
    run_in_worker(recover_draft_turns())
