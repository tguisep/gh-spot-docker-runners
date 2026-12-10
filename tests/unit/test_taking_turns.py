"""Everything that changes the fleet takes turns: ticks, retirements, reloads, shutdown.

Each of them reads the fleet, decides, and writes it back. Interleaved, they act on a picture
the other has already changed — two ticks both launch into the same headroom.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from ghspot.application.commands.housekeeping import ReclaimHostSpace
from ghspot.application.reconciliation import CredentialGroup
from ghspot.composition import Application
from ghspot.domain.model.events import RunnerRetired
from ghspot.domain.model.runner import RunnerState
from ghspot.domain.ports.backend import PruneRequest
from ghspot.infrastructure.config.settings import DaemonSettings, GitHubSettings, Settings
from tests.unit.conftest import REPO, make_job, make_spec
from tests.unit.test_reconciliation import TEMPLATE, Harness, build


def application_over(harness: Harness) -> Application:
    """The real Application around the reconciliation harness's fakes."""
    return Application(
        settings=Settings(credentials=(GitHubSettings(),), daemon=DaemonSettings(), pools=()),
        credentials={
            "default": CredentialGroup(
                forge=harness.forge, provision=harness.provision, retire=harness.retire
            )
        },
        backend=harness.backend,  # type: ignore[arg-type]
        runners=harness.repository,  # type: ignore[arg-type]
        events=harness.events,  # type: ignore[arg-type]
        runner_logs=harness.runner_logs,  # type: ignore[arg-type]
        queue=harness.queue,  # type: ignore[arg-type]
        reconciler=harness.service,
        housekeeping=ReclaimHostSpace(
            backend=harness.backend,
            clock=harness.clock,
            every=timedelta(hours=1),
            request=PruneRequest(),
        ),
        clock=harness.clock,  # type: ignore[arg-type]
    )


async def test_two_ticks_asked_for_at_once_do_not_overshoot_max_runners() -> None:
    """`POST /reconcile` used to run a tick beside the loop's own. Both saw the same
    headroom and both launched into it: four containers in a pool capped at two."""
    harness = build(make_spec(max_runners=2, max_launch_per_tick=2))
    harness.forge.queued[REPO] = [make_job(n) for n in range(5)]
    application = application_over(harness)

    await asyncio.gather(application.tick(), application.tick())

    assert len(harness.backend.created) == 2


async def test_no_tick_runs_once_the_fleet_is_being_retired() -> None:
    """A tick asked for through the API during shutdown would start runners that nothing is
    left to retire."""
    harness = build(make_spec(min_idle=1))
    application = application_over(harness)
    await application.tick()
    assert len(harness.backend.created) == 1

    count, failed = await application.retire_fleet(reason="daemon stopping")
    report = await application.tick()

    assert (count, failed) == (1, [])
    assert len(harness.backend.created) == 1
    assert report.launched == 0 and report.errors


async def test_retiring_a_runner_a_tick_already_retired_keeps_the_newer_record() -> None:
    """A stop request reads the runner, then waits for its turn. If a tick retired it in the
    meantime, saving the copy read earlier would put back a state the fleet has moved past."""
    harness = build()
    application = application_over(harness)
    runner = await harness.provision(harness.spec, TEMPLATE)
    assert runner.github_runner_id is not None
    stale = await harness.repository.get(runner.id)
    assert stale is not None
    harness.forge.deregister(runner.github_runner_id)
    await application.tick()

    current = await application.retire(stale, reason="stopped via the API")

    assert current.state is RunnerState.RETIRED
    retirements = [e for e in harness.events.events if isinstance(e, RunnerRetired)]
    assert len(retirements) == 1


async def test_a_retirement_waits_for_the_tick_in_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not merely 'eventually consistent': the stop starts only once the tick has finished."""
    harness = build(make_spec(min_idle=1))
    application = application_over(harness)
    await application.tick()
    (runner,) = await harness.repository.list_active()

    order: list[str] = []
    original_tick = harness.service.tick

    async def slow_tick() -> object:
        order.append("tick started")
        await asyncio.sleep(0.01)
        report = await original_tick()
        order.append("tick finished")
        return report

    monkeypatch.setattr(harness.service, "tick", slow_tick)

    async def stop() -> None:
        await asyncio.sleep(0)
        order.append("stop asked")
        await application.retire(runner, reason="stopped via the API")
        order.append("stop done")

    await asyncio.gather(application.tick(), stop())

    assert order == ["tick started", "stop asked", "tick finished", "stop done"]
