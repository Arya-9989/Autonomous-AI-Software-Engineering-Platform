"""Transient provider failures: automatic retries that resume at the failed stage, and manual
retries of failed jobs (POST /jobs/{id}/retry). Completed stages are never paid for twice."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from pydantic import BaseModel
from sqlalchemy import func, select, update

from autoswe.budget import TokenBudgetExceededError
from autoswe.checkpoints import StageCheckpoints
from autoswe.events import JobNotifier
from autoswe.llm.base import (
    LLMConfigurationError,
    LLMOutputError,
    LLMRefusalError,
    LLMRequest,
    LLMResponse,
    LLMTransientError,
    LLMTruncatedError,
    TokenUsage,
)
from autoswe.llm.offline import OfflineProvider
from autoswe.metering import MeteredProvider
from autoswe.models import (
    Job,
    JobStatus,
    PrincipalUsage,
    StageAnswer,
    StageRun,
    StageStatus,
    utcnow,
)
from autoswe.observability import REGISTRY
from autoswe.pipeline import prompts
from autoswe.pipeline.agents import PipelineState, prompt_version
from autoswe.pipeline.artifacts import (
    FileBundle,
    GeneratedFile,
    RepairRequest,
    ReviewReport,
    StageName,
)
from autoswe.pipeline.orchestrator import Orchestrator
from autoswe.pipeline.validation import Limits
from autoswe.pricing import PricingTable
from autoswe.repository import BudgetRefusedError, JobRepository, Reservation
from autoswe.stacks import Stack
from tests.conftest import ALICE, BOB, AppHarness, HarnessFactory
from tests.fakes import PricedProvider, ScriptedProvider, registry_with

RETRYING = {"job_transient_retries": 2, "job_retry_delay_s": 0}


def _flaky(failures: int, exc: type[Exception] = LLMTransientError) -> Any:
    """An override that raises ``failures`` times, then answers like the offline provider."""
    remaining = [failures]

    async def override(request: LLMRequest[Any]) -> BaseModel:
        if remaining[0] > 0:
            remaining[0] -= 1
            raise exc("provider overloaded (529)")
        output: BaseModel = (await OfflineProvider().generate(request)).output
        return output

    return override


async def _events(harness: AppHarness, job_id: str) -> list[tuple[str, dict[str, Any]]]:
    async with harness.app.state.services.db.session() as session:
        rows = await JobRepository(session).events_after(job_id, 0, limit=500)
    return [(row.type, row.payload) for row in rows]


def _architect_failures(provider: ScriptedProvider, reason: str) -> float:
    labels = {"stage": "architect", "provider": provider.name, "reason": reason}
    return REGISTRY.get_sample_value("autoswe_stage_failures_total", labels) or 0


async def test_a_transient_failure_resumes_at_the_failed_stage(
    harness_factory: HarnessFactory,
) -> None:
    provider = ScriptedProvider({"architect": _flaky(1)})
    harness = await harness_factory(registry=registry_with(provider), **RETRYING)
    failures = _architect_failures(provider, "transient")
    job = await harness.wait_for((await harness.submit())["id"], {"succeeded", "failed"})

    assert job["status"] == "succeeded", job["error"]
    assert job["retries"] == 1 and job["run_after"] is None
    assert _architect_failures(provider, "transient") == failures + 1  # counted, though retried
    assert provider.calls.count("analyst") == 1  # the completed stage was not run (or billed) again
    assert provider.calls.count("architect") == 2
    assert {stage["status"] for stage in job["stages"]} == {"succeeded"}
    events = await _events(harness, job["id"])
    kinds = [kind for kind, _ in events]
    scheduled = next(payload for kind, payload in events if kind == "job.retry_scheduled")
    assert scheduled["stage"] == "architect" and scheduled["attempt"] == 1
    assert "overloaded" in scheduled["error"]
    resumed = next(payload for kind, payload in events if kind == "job.resumed")
    assert resumed == {"stages": ["analyze"], "attempt": 2}
    assert (
        kinds.index("job.retry_scheduled")
        < kinds.index("job.resumed")
        < kinds.index("job.succeeded")
    )
    assert kinds.count("job.started") == 2


async def test_retries_are_bounded(harness_factory: HarnessFactory) -> None:
    provider = ScriptedProvider({"coder": _flaky(10)})
    harness = await harness_factory(
        registry=registry_with(provider), job_transient_retries=1, job_retry_delay_s=0
    )
    job = await harness.wait_for((await harness.submit())["id"], {"succeeded", "failed"})
    assert job["status"] == "failed"
    assert "overloaded" in job["error"] and job["retries"] == 1
    assert provider.calls.count("coder") == 2
    assert provider.calls.count("analyst") == provider.calls.count("architect") == 1
    statuses = [stage["status"] for stage in job["stages"]]
    assert statuses == ["succeeded", "succeeded", "failed", "skipped", "skipped"]


async def test_errors_that_retrying_cannot_fix_fail_at_once(
    harness_factory: HarnessFactory,
) -> None:
    provider = ScriptedProvider({"architect": _flaky(1, LLMOutputError)})
    harness = await harness_factory(registry=registry_with(provider), **RETRYING)
    job = await harness.wait_for((await harness.submit())["id"], {"succeeded", "failed"})
    assert job["status"] == "failed" and job["retries"] == 0
    assert provider.calls.count("architect") == 1


async def test_a_failed_job_is_retried_from_the_failed_stage(
    harness_factory: HarnessFactory,
) -> None:
    provider = ScriptedProvider({"devops": _flaky(1)})
    harness = await harness_factory(registry=registry_with(provider), job_transient_retries=0)
    job_id = (await harness.submit())["id"]
    failed = await harness.wait_for(job_id, {"succeeded", "failed"})
    assert failed["status"] == "failed"

    other = await harness.client.post(f"/api/v1/jobs/{job_id}/retry", headers=BOB)
    assert other.status_code == 404
    response = await harness.client.post(f"/api/v1/jobs/{job_id}/retry", headers=ALICE)
    assert response.status_code == 202, response.text
    assert response.json()["status"] in {"queued", "running"}
    assert response.json()["error"] is None

    job = await harness.wait_for(job_id, {"succeeded", "failed"})
    assert job["status"] == "succeeded", job["error"]
    for agent in ("analyst", "architect", "coder"):
        assert provider.calls.count(agent) == 1, agent
    assert provider.calls.count("devops") == 2
    kinds = [kind for kind, _ in await _events(harness, job_id)]
    assert kinds.count("job.failed") == 1 and "job.retried" in kinds
    files = (await harness.client.get(f"/api/v1/jobs/{job_id}/files", headers=ALICE)).json()
    assert {"app/main.py", "Dockerfile"} <= {file["path"] for file in files}

    again = await harness.client.post(f"/api/v1/jobs/{job_id}/retry", headers=ALICE)
    assert again.status_code == 409
    assert again.json()["detail"] == "Only a failed job can be retried; it is succeeded"


async def test_a_requeued_job_waits_until_its_retry_time(harness_factory: HarnessFactory) -> None:
    harness = await harness_factory(worker_enabled=False)
    job_id = (await harness.submit())["id"]
    db = harness.app.state.services.db
    async with db.session() as session:
        repo = JobRepository(session)
        assert await repo.claim_next("w1") == job_id
        retry = await repo.schedule_retry(job_id, stage="analyze", delay_s=60, error="429")
        assert retry == 1
        assert await repo.schedule_retry(job_id, stage="analyze", delay_s=60, error="x") is None
        assert await repo.claim_next("w1") is None  # not before run_after
        await session.execute(
            update(Job).where(Job.id == job_id).values(run_after=utcnow() - timedelta(seconds=1))
        )
        await session.commit()
        assert await repo.claim_next("w1") == job_id
    detail = (await harness.client.get(f"/api/v1/jobs/{job_id}", headers=ALICE)).json()
    assert detail["status"] == "running" and detail["retries"] == 1
    assert detail["run_after"] is None  # only reported while the job waits


async def test_a_retry_needs_room_in_the_budget(harness_factory: HarnessFactory) -> None:
    class FlakyPriced(PricedProvider):
        fail = True

        async def generate[T: BaseModel](self, request: LLMRequest[T]) -> LLMResponse[T]:
            if request.agent == "reviewer" and self.fail:
                raise LLMTransientError("overloaded")
            return await super().generate(request)

    provider = FlakyPriced()
    harness = await harness_factory(
        registry=registry_with(provider), token_budgets="alice:1000000",
        job_token_reservation=50_000, job_transient_retries=0,
    )  # fmt: skip
    job_id = (await harness.submit())["id"]
    assert (await harness.wait_for(job_id, {"succeeded", "failed"}))["status"] == "failed"
    async with harness.app.state.services.db.session() as session:
        await session.execute(
            update(PrincipalUsage)
            .where(PrincipalUsage.principal == "alice")
            .values(used_tokens=999_999)
        )
        await session.commit()
    refused = await harness.client.post(f"/api/v1/jobs/{job_id}/retry", headers=ALICE)
    assert refused.status_code == 402
    assert refused.json()["code"] == "token_budget_exceeded"
    job = (await harness.client.get(f"/api/v1/jobs/{job_id}", headers=ALICE)).json()
    assert job["status"] == "failed"  # unchanged: the refused reservation left no trace

    async with harness.app.state.services.db.session() as session:
        await session.execute(update(PrincipalUsage).values(used_tokens=0))
        await session.commit()
    provider.fail = False
    calls_before = provider.calls
    assert (
        await harness.client.post(f"/api/v1/jobs/{job_id}/retry", headers=ALICE)
    ).status_code == 202
    job = await harness.wait_for(job_id, {"succeeded", "failed"})
    assert job["status"] == "succeeded", job["error"]
    assert provider.calls - calls_before == 1  # only the reviewer ran again


async def test_retry_of_a_job_that_is_not_failed_is_refused(
    harness_factory: HarnessFactory,
) -> None:
    harness = await harness_factory(worker_enabled=False, max_active_jobs_per_owner=1)
    job_id = (await harness.submit())["id"]
    response = await harness.client.post(f"/api/v1/jobs/{job_id}/retry", headers=ALICE)
    assert response.status_code == 409
    assert response.json()["detail"] == "Only a failed job can be retried; it is queued"
    async with harness.app.state.services.db.session() as session:
        repo = JobRepository(session)
        assert not await repo.retry_failed(job_id, "alice")  # still queued
        assert not await repo.retry_failed(job_id, "bob")  # not bob's
        await session.execute(update(Job).where(Job.id == job_id).values(status=JobStatus.FAILED))
        await session.commit()
        with pytest.raises(BudgetRefusedError):
            await repo.retry_failed(job_id, "alice", Reservation(utcnow(), 1_000, 10))
        assert await repo.status_of(job_id) is JobStatus.FAILED
    await harness.submit()  # the one active job this key may have
    busy = await harness.client.post(f"/api/v1/jobs/{job_id}/retry", headers=ALICE)
    assert busy.status_code == 429


async def test_a_checkpoint_that_no_longer_validates_is_rerun(
    harness_factory: HarnessFactory,
) -> None:
    provider = ScriptedProvider({"architect": _flaky(1)})
    harness = await harness_factory(registry=registry_with(provider), job_transient_retries=0)
    job_id = (await harness.submit())["id"]
    assert (await harness.wait_for(job_id, {"succeeded", "failed"}))["status"] == "failed"
    async with harness.app.state.services.db.session() as session:
        await session.execute(
            update(Job).where(Job.id == job_id).values(requirements={"schema": "from v0"})
        )
        await session.commit()
    assert (
        await harness.client.post(f"/api/v1/jobs/{job_id}/retry", headers=ALICE)
    ).status_code == 202
    job = await harness.wait_for(job_id, {"succeeded", "failed"})
    assert job["status"] == "succeeded", job["error"]
    assert provider.calls.count("analyst") == 2  # its stored requirements could not be used


# --- prompt version: a finished stage is only reused if its prompt has not changed ---------------


async def _failed_at_devops(harness_factory: HarnessFactory) -> tuple[Any, AppHarness, str]:
    provider = ScriptedProvider({"devops": _flaky(1)})
    harness = await harness_factory(registry=registry_with(provider), job_transient_retries=0)
    job_id = (await harness.submit())["id"]
    assert (await harness.wait_for(job_id, {"succeeded", "failed"}))["status"] == "failed"
    return provider, harness, job_id


async def _set_version(harness: AppHarness, job_id: str, stage: str, version: str | None) -> None:
    async with harness.app.state.services.db.session() as session:
        await session.execute(
            update(StageRun)
            .where(StageRun.job_id == job_id, StageRun.name == stage)
            .values(prompt_version=version)
        )
        await session.commit()


async def _retry(harness: AppHarness, job_id: str) -> dict[str, Any]:
    response = await harness.client.post(f"/api/v1/jobs/{job_id}/retry", headers=ALICE)
    assert response.status_code == 202
    job = await harness.wait_for(job_id, {"succeeded", "failed"})
    assert job["status"] == "succeeded", job["error"]
    return job


async def test_a_stage_stores_the_prompt_version_it_ran_with(
    harness_factory: HarnessFactory,
) -> None:
    _, harness, job_id = await _failed_at_devops(harness_factory)
    async with harness.app.state.services.db.session() as session:
        rows = (await session.execute(select(StageRun).where(StageRun.job_id == job_id))).scalars()
        versions = {row.name: (row.status.value, row.prompt_version) for row in rows}
    for stage in ("analyze", "architect", "implement"):
        assert versions[stage] == ("succeeded", prompt_version(StageName(stage), Stack.PYTHON))
    assert versions["devops"][1] is None  # it failed: nothing to reuse


async def test_unchanged_prompts_restore_every_finished_stage(
    harness_factory: HarnessFactory,
) -> None:
    provider, harness, job_id = await _failed_at_devops(harness_factory)
    await _retry(harness, job_id)
    for agent in ("analyst", "architect", "coder"):
        assert provider.calls.count(agent) == 1, agent
    assert provider.calls.count("devops") == 2


async def test_a_changed_prompt_reruns_that_stage_and_the_later_ones(
    harness_factory: HarnessFactory,
) -> None:
    provider, harness, job_id = await _failed_at_devops(harness_factory)
    await _set_version(harness, job_id, "architect", "0" * 64)
    await _retry(harness, job_id)
    assert provider.calls.count("analyst") == 1  # earlier stage restored
    assert provider.calls.count("architect") == 2
    assert provider.calls.count("coder") == 2  # later stages depend on it
    events = await _events(harness, job_id)
    notes = [
        p["message"] for kind, p in events if kind == "stage.log" and "changed" in p["message"]
    ]
    assert notes == ["The architect prompt changed since it ran; running it again"]


async def test_a_stage_without_a_stored_version_is_rerun(
    harness_factory: HarnessFactory,
) -> None:
    provider, harness, job_id = await _failed_at_devops(harness_factory)
    await _set_version(harness, job_id, "implement", None)  # a row from before versions existed
    await _retry(harness, job_id)
    assert provider.calls.count("analyst") == provider.calls.count("architect") == 1
    assert provider.calls.count("coder") == 2


async def test_stages_after_a_stop_are_reset_so_a_later_attempt_does_not_restore_them(
    harness_factory: HarnessFactory,
) -> None:
    provider, harness, job_id = await _failed_at_devops(harness_factory)
    db = harness.app.state.services.db
    orchestrator = Orchestrator(db, registry_with(provider), JobNotifier(), limits=Limits())

    async def restore() -> list[StageName]:
        async with db.session() as session:
            job = await JobRepository(session).get(job_id)
        assert job is not None
        return await orchestrator._restore(job, PipelineState(spec=job.spec, stack=Stack.PYTHON))

    await _set_version(harness, job_id, "architect", "0" * 64)
    assert await restore() == [StageName.ANALYZE]  # architect's prompt changed: it reruns
    # The architect reruns and succeeds, then the worker stops before implement starts.
    async with db.session() as session:
        await session.execute(
            update(StageRun)
            .where(StageRun.job_id == job_id, StageRun.name == "architect")
            .values(
                status=StageStatus.SUCCEEDED,
                prompt_version=prompt_version(StageName.ARCHITECT, Stack.PYTHON),
            )
        )
        await session.commit()
    assert await restore() == [StageName.ANALYZE, StageName.ARCHITECT]  # not implement
    async with db.session() as session:
        rows = (await session.execute(select(StageRun).where(StageRun.job_id == job_id))).scalars()
        implement = next(row for row in rows if row.name == "implement")
    assert implement.status is StageStatus.PENDING and implement.prompt_version is None


def test_the_prompt_version_is_stable_and_follows_the_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = {stage: prompt_version(stage, Stack.PYTHON) for stage in StageName}
    assert before == {stage: prompt_version(stage, Stack.PYTHON) for stage in StageName}
    assert all(len(version) == 64 for version in before.values())
    assert prompt_version(StageName.IMPLEMENT, Stack.GO) != before[StageName.IMPLEMENT]
    try:
        monkeypatch.setattr(prompts, "REPAIR", prompts.REPAIR + "\nBe terse.")
        monkeypatch.setitem(prompts._PYTHON, "repair", prompts.REPAIR)
        prompts.system.cache_clear()  # prompts.system caches by role
        after = {stage: prompt_version(stage, Stack.PYTHON) for stage in StageName}
        assert after.pop(StageName.REVIEW) != before.pop(StageName.REVIEW)  # a reviewer prompt
        assert after == before  # no other stage uses it
    finally:  # the cache must not keep the patched prompt for later tests
        monkeypatch.undo()
        prompts.system.cache_clear()


def test_backoff_doubles_with_jitter_and_is_capped() -> None:
    orchestrator = Orchestrator.__new__(Orchestrator)
    orchestrator._retry_delay_s = 30.0
    for attempt, base in ((1, 30.0), (2, 60.0), (3, 120.0), (9, 600.0)):
        delays = [orchestrator._retry_delay(attempt) for _ in range(50)]
        assert all(0.8 * base <= delay <= 1.2 * base for delay in delays), attempt


# --- checkpoints inside a stage ------------------------------------------------------------------


async def _broken_code(request: LLMRequest[Any]) -> BaseModel:
    """The offline project with a syntax error, so the reviewer has to ask for a repair."""
    bundle = (await OfflineProvider().generate(request)).output
    files = [
        f.model_copy(update={"content": "def broken(:\n"}) if f.path == "app/main.py" else f
        for f in bundle.files
    ]
    return FileBundle(files=files)


def _repair(request: LLMRequest[Any]) -> BaseModel:
    files = RepairRequest.model_validate(request.context["repair"]).files
    return FileBundle(files=[f.model_copy(update={"content": "VALUE = 1\n"}) for f in files])


async def _saved_answers(harness: AppHarness) -> int:
    async with harness.app.state.services.db.session() as session:
        query = select(func.count()).select_from(StageAnswer)
        return int((await session.execute(query)).scalar_one())


async def test_a_resumed_reviewer_does_not_pay_for_its_repair_again(
    harness_factory: HarnessFactory,
) -> None:
    provider = ScriptedProvider(
        {"coder": _broken_code, "coder.repair": _repair, "reviewer": _flaky(1)}
    )
    harness = await harness_factory(registry=registry_with(provider), **RETRYING)
    job = await harness.wait_for((await harness.submit())["id"], {"succeeded", "failed"})

    assert job["status"] == "succeeded", job["error"]
    assert provider.calls.count("reviewer") == 2
    assert provider.calls.count("coder.repair") == 1  # the saved answer was reused
    logs = [p["message"] for kind, p in await _events(harness, job["id"]) if kind == "stage.log"]
    assert "Reusing the coder.repair answer saved by an earlier attempt" in logs
    path = f"/api/v1/jobs/{job['id']}/files/app/main.py"
    main = await harness.client.get(path, headers=ALICE)
    assert "VALUE = 1" in main.text  # and applied
    assert await _saved_answers(harness) == 0  # the finished stage is the checkpoint now


async def test_a_crash_while_saving_a_finished_stage_loses_nothing_and_reruns_for_free(
    harness_factory: HarnessFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The reviewer's repair replaces the coder's app/main.py. Saved in separate commits, a crash
    # after the files but before "done" left the repair filed under an unfinished stage, and the
    # retry deleted it: the coder's file was gone and the rerun reviewed a different project.
    original = JobRepository.update_stage
    crashed: list[str] = []

    async def crash_once(self: JobRepository, job_id: str, stage: str, **values: Any) -> None:
        if stage == "review" and values.get("status") is StageStatus.SUCCEEDED and not crashed:
            crashed.append(stage)
            raise ConnectionError("worker lost its database connection")
        await original(self, job_id, stage, **values)

    monkeypatch.setattr(JobRepository, "update_stage", crash_once)
    provider = ScriptedProvider({"coder": _broken_code, "coder.repair": _repair})
    harness = await harness_factory(registry=registry_with(provider), job_transient_retries=0)
    job_id = (await harness.submit())["id"]
    failed = await harness.wait_for(job_id, {"succeeded", "failed"})
    assert crashed and failed["status"] == "failed"
    assert next(s for s in failed["stages"] if s["name"] == "review")["status"] != "succeeded"
    paid = list(provider.calls)
    assert paid.count("coder.repair") == 1 and paid.count("reviewer") == 1

    await harness.client.post(f"/api/v1/jobs/{job_id}/retry", headers=ALICE)
    job = await harness.wait_for(job_id, {"succeeded", "failed"})

    assert job["status"] == "succeeded", job["error"]
    assert provider.calls == paid  # every answer came from the checkpoint: no new model calls
    main = await harness.client.get(f"/api/v1/jobs/{job_id}/files/app/main.py", headers=ALICE)
    assert "VALUE = 1" in main.text
    assert await _saved_answers(harness) == 0
    clean = await harness.wait_for((await harness.submit())["id"], {"succeeded", "failed"})
    assert clean["status"] == "succeeded"

    async def paths(job: str) -> list[str]:
        files = await harness.client.get(f"/api/v1/jobs/{job}/files", headers=ALICE)
        return sorted(f["path"] for f in files.json())

    assert await paths(job_id) == await paths(clean["id"])  # as if it had never crashed


def test_validation_does_not_depend_on_the_order_files_were_added() -> None:
    # A live run adds files stage by stage; a resumed run reloads them by path. The report goes
    # into the reviewer's prompt, so both orders must give the identical report.
    broken = [GeneratedFile(path=p, content="def broken(:\n") for p in ("z.py", "a.py")]
    reports = []
    for files in (broken, broken[::-1]):
        state = PipelineState(spec="x")
        state.files = {f.path: f for f in files}
        reports.append(state.validate().model_dump())
    assert reports[0] == reports[1]
    assert len(reports[0]["issues"]) >= 2


async def test_a_saved_answer_is_not_reused_for_a_different_request(
    harness_factory: HarnessFactory,
) -> None:
    provider = ScriptedProvider(
        {"coder": _broken_code, "coder.repair": _repair, "reviewer": _flaky(1)}
    )
    harness = await harness_factory(registry=registry_with(provider), job_transient_retries=0)
    job_id = (await harness.submit())["id"]
    assert (await harness.wait_for(job_id, {"succeeded", "failed"}))["status"] == "failed"
    assert await _saved_answers(harness) == 1
    async with harness.app.state.services.db.session() as session:
        await session.execute(update(StageAnswer).values(request_sha256="0" * 64))
        await session.commit()
    await harness.client.post(f"/api/v1/jobs/{job_id}/retry", headers=ALICE)
    assert (await harness.wait_for(job_id, {"succeeded", "failed"}))["status"] == "succeeded"
    assert provider.calls.count("coder.repair") == 2


@pytest.mark.parametrize(
    ("error", "kept"),
    [
        (RuntimeError, 0), (LLMOutputError, 0), (LLMRefusalError, 0),
        (LLMConfigurationError, 1), (LLMTransientError, 1),
    ],
)  # fmt: skip
async def test_saved_answers_survive_unless_they_may_be_the_problem(
    harness_factory: HarnessFactory, error: type[Exception], kept: int
) -> None:
    provider = ScriptedProvider(
        {"coder": _broken_code, "coder.repair": _repair, "reviewer": _flaky(1, error)}
    )
    harness = await harness_factory(registry=registry_with(provider), job_transient_retries=0)
    job_id = (await harness.submit())["id"]
    assert (await harness.wait_for(job_id, {"succeeded", "failed"}))["status"] == "failed"
    assert await _saved_answers(harness) == kept

    await harness.client.post(f"/api/v1/jobs/{job_id}/retry", headers=ALICE)
    assert (await harness.wait_for(job_id, {"succeeded", "failed"}))["status"] == "succeeded"
    assert provider.calls.count("coder.repair") == 2 - kept


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (LLMTransientError, "transient"), (LLMConfigurationError, "configuration"),
        (LLMRefusalError, "refusal"), (LLMOutputError, "invalid_output"),
        (LLMTruncatedError, "truncated"), (TokenBudgetExceededError, "budget"),
        (RuntimeError, "crash"),
    ],
)  # fmt: skip
async def test_a_failed_stage_is_counted_by_reason(
    harness_factory: HarnessFactory, error: type[Exception], reason: str
) -> None:
    provider = ScriptedProvider({"architect": _flaky(1, error)})
    harness = await harness_factory(registry=registry_with(provider), job_transient_retries=0)
    before = _architect_failures(provider, reason)
    job = await harness.wait_for((await harness.submit())["id"], {"succeeded", "failed"})
    assert job["status"] == "failed"
    assert _architect_failures(provider, reason) == before + 1


async def test_failed_calls_are_billed_and_one_stage_cannot_spend_everything(
    harness_factory: HarnessFactory,
) -> None:
    class Dropping(PricedProvider):
        """Every coder call loses its connection after using 1,200 tokens."""

        broken = True
        coder_calls = 0

        async def generate[T: BaseModel](self, request: LLMRequest[T]) -> LLMResponse[T]:
            if request.agent == "coder":
                self.coder_calls += 1
                if self.broken:
                    error = LLMTransientError("connection lost")
                    error.billed = ((self.model, TokenUsage(1_000, 200)),)
                    error.usage_complete = False
                    raise error
            return await super().generate(request)

    provider = Dropping()
    harness = await harness_factory(
        registry=registry_with(provider), job_transient_retries=10, job_retry_delay_s=0,
        stage_token_limit=3_000,
    )  # fmt: skip
    job_id = (await harness.submit())["id"]
    job = await harness.wait_for(job_id, {"succeeded", "failed"})
    assert job["status"] == "failed" and job["error_code"] == "stage_token_limit_exceeded"
    assert provider.coder_calls == 3  # 3 * 1,200 >= 3,000: not retried again
    assert job["input_tokens"] == 5 * 1_000 and job["output_tokens"] == 5 * 200
    assert job["cost_usd"] > 0 and job["cost_complete"] is False
    usage = (await harness.client.get("/api/v1/usage", headers=ALICE)).json()["usage"]
    assert usage["input_tokens"] + usage["output_tokens"] == 5 * 1_200  # the ledger agrees

    provider.broken = False  # a manual retry gets a fresh allowance
    await harness.client.post(f"/api/v1/jobs/{job_id}/retry", headers=ALICE)
    job = await harness.wait_for(job_id, {"succeeded", "failed"})
    assert job["status"] == "succeeded", job["error"]


async def test_the_stage_limit_never_stops_a_stage_that_does_not_fail(
    harness_factory: HarnessFactory,
) -> None:
    harness = await harness_factory(registry=registry_with(PricedProvider()), stage_token_limit=1)
    job = await harness.wait_for((await harness.submit())["id"], {"succeeded", "failed"})
    assert job["status"] == "succeeded", job["error"]


async def test_cancelling_a_waiting_job_drops_its_saved_answers(
    harness_factory: HarnessFactory,
) -> None:
    provider = ScriptedProvider(
        {"coder": _broken_code, "coder.repair": _repair, "reviewer": _flaky(1)}
    )
    harness = await harness_factory(
        registry=registry_with(provider), job_transient_retries=1, job_retry_delay_s=600
    )
    job_id = (await harness.submit())["id"]
    for _ in range(400):  # until the failed review has put the job back in the queue
        if "reviewer" in provider.calls and await _status(harness, job_id) == "queued":
            break
        await asyncio.sleep(0.05)
    assert await _saved_answers(harness) == 1
    async with harness.app.state.services.db.session() as session:
        assert await JobRepository(session).request_cancel(job_id) == "cancelled"
    assert await _saved_answers(harness) == 0


async def _status(harness: AppHarness, job_id: str) -> str:
    body = (await harness.client.get(f"/api/v1/jobs/{job_id}", headers=ALICE)).json()
    return str(body["status"])


async def test_saved_answers_are_served_once_each_and_only_if_still_valid(
    harness_factory: HarnessFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await harness_factory(worker_enabled=False)
    job_id = (await harness.submit())["id"]
    db = harness.app.state.services.db
    scores = iter(range(1, 10))

    def review(_request: LLMRequest[Any]) -> BaseModel:
        return ReviewReport(summary="ok", score=next(scores), findings=[])

    request = LLMRequest(agent="reviewer", system="s", prompt="p", output_type=ReviewReport)

    async def attempt() -> StageCheckpoints:
        inner = MeteredProvider(ScriptedProvider({"reviewer": review}), PricingTable.load())
        return await StageCheckpoints(inner, db, job_id, "review").load()

    first = await attempt()
    assert [(await first.generate(request)).output.score for _ in range(2)] == [1, 2]
    second = await attempt()
    assert second.spent == 2 * 30  # kept across attempts
    assert [(await second.generate(request)).output.score for _ in range(3)] == [1, 2, 3]
    assert second.spent == 3 * 30  # only the new call cost anything

    async with db.session() as session:
        await session.execute(update(StageAnswer).values(output={"schema": "from v0"}))
        await session.commit()
    third = await attempt()
    assert (await third.generate(request)).output.score == 4

    async def no_database(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("database is gone")

    monkeypatch.setattr(JobRepository, "record_call", no_database)
    fourth = await attempt()
    other = LLMRequest(agent="reviewer", system="s", prompt="q", output_type=ReviewReport)
    assert (await fourth.generate(other)).output.score == 5  # the paid answer is not lost
